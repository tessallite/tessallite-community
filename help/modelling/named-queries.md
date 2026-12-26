---
title: "Named Queries"
audience: modeller
area: modelling
updated: 2026-10-09
---

## What this covers

The **Named Queries** panel in Model Builder is one place to create and manage three kinds of reusable, named objects. Each is referenced by an `@name`, and each suits a different way of connecting. A kind selector at the top of the panel switches between them:

| Kind | What it is | Where users reach it | How it is referenced |
|---|---|---|---|
| **MDX Named Sets** | A saved set of dimension members, evaluated in the XMLA engine at query time. | Excel PivotTable, Power BI (XMLA). | `CUBESET` / `CUBERANKEDMEMBER` formulas. |
| **Tessallite Named Lists** | A stored list of member values that expands into an `IN (...)` clause. | SQL / JDBC / REST. | `... WHERE col IN (@ListName)` |
| **Named Queries** | A saved whole-table question whose answer is materialised and served directly. | SQL / JDBC / REST, and the XMLA/DAX catalogue (Excel, Power BI). | `SELECT * FROM @Name` |

![The Named Queries panel of a model. A kind selector at the top switches between MDX Named Sets, Tessallite Named Lists, and Named Queries. Each object is listed as a card with its kind chip, a channel badge (XMLA or SQL), a status/health chip, Edit and Delete actions, a plain-language description, and a display folder.](../assets/screencaps/named-sets-panel.png)

Pick the kind that matches how your users connect: MDX Named Sets for Excel/Power BI member sets, Tessallite Named Lists for SQL filter lists, and Named Queries when you want a whole named table served fast. This article covers all three, then the governance they share.

---

## Working selection and stored results

Named-object choices and previews use the current [Persona/Fact group selection](model-canvas-tour.md#working-persona-and-fact-group). The existing binding owner decides whether each stored definition is usable. A matching name or caption is not a permission; stable object IDs associate the returned verdict with the inspected card.

Viewers see only deployed Named Queries available to their current persona and fact group. Viewers see an empty catalogue when the model has no deployment. Changing the selection clears the cards until the new catalogue loads. Modellers can still inspect draft definitions.

An excluded card, stale editor or unavailable verdict cannot modify, validate, preview, delete or restore the object. Scoped SQL definitions are qualified through the existing governed validation owner before supported saves. Member previews use the same current group and persona.

With a working persona or fact group selected, previews of saved MDX Named Sets and Tessallite Named Lists use their deployed definitions. Clear the working selection in Model Builder to preview a saved draft.

**Refresh now** for shared Named Query results or computed Named List membership remains model-wide, and is disabled while scoped. Clear the explicit working scope before that shared refresh, subject to ordinary permissions. A historical artifact whose selected-group applicability cannot be proved is refused, not treated as a fresh scoped result or silently served unscoped.

---

## The panel in Model Builder

Open a model in Model Builder and open the **Named Queries** panel. The kind selector at the top chooses which kind you are looking at; the list below shows the existing objects of that kind as cards. Each card shows the object's name, a kind chip and a channel badge, its status or health, its display folder, and a plain-language description, plus **Edit** and **Delete** actions gated by your role (a modeller authors and edits; deploy follows the model's deploy permission). **Add** opens the editor for the selected kind.

All three kinds are **governed model content**: they travel in the model's deployed snapshot, follow the same certification lifecycle, and only reach users after the model is deployed (see *Certification and governance* and *Deploy semantics* below).

---

## Deployed vs. Define: two views of the same MDX Named Sets

The panel that opens MDX Named Sets from the toolbelt shows two tabs: **Deployed** and **Define**.

- **Define** is the authoring surface described in the rest of this page — the live list you edit, backed by whatever is currently saved to the model's draft, whether or not it has been deployed yet.
- **Deployed** is a read-only viewer of exactly what BI tools currently see: only sets that belong to the **last deployed** model version, grouped by folder, with a certification filter. It exists so a modeller can check what Excel and Power BI actually query right now without leaving Model Builder, opening a separate BI client, or guessing whether an edit has gone live.

This split matters because editing a definition never changes what BI tools see until you deploy (see *Deploy semantics* below) — a set you just created or renamed only appears under **Deployed** after that deploy completes. If you edit a set and it still looks unchanged in Excel, check **Deployed** first: if the edit is not there either, the model has not been redeployed since you made it.

The KPI Scorecard panel uses the identical Deployed/Define split for the same reason: separating "what I am authoring" from "what is actually live" for any governed model object.

---

## MDX Named Sets

An MDX Named Set is a reusable collection of dimension members expressed in MDX. It resolves inside the XMLA engine at query time, so it is the right kind for Excel PivotTables and Power BI.

### Types

| Type | Description | When to use |
|---|---|---|
| **Fixed members** | A hand-picked list of specific dimension members. | When the members are stable and known in advance — e.g., a list of strategic accounts. |
| **Top N / Bottom N** | The top or bottom N members ranked by a measure. | When the membership should follow the data — e.g., top 10 products by revenue. Deploy publishes the definition; the members are worked out each time the set is used (see below). |
| **Filtered** | Members matching one or more conditions on dimension attributes. | When membership is defined by business rules — e.g., customers in a region with orders above a threshold. |
| **Advanced MDX** | A raw MDX set expression. | When the other builder types cannot express the logic. Preview is not available for raw MDX; deploy and use a BI tool to see results. |

### Creating an MDX Named Set

For advanced MDX ranking with `TopCount` or `BottomCount`, use a literal count
and one deployed measure as the ordering argument. To rank by margin or a ratio,
define that measure in the model first. Inline arithmetic, wrappers and extra
arguments produce an unsupported-query error rather than an incomplete ranking.
Composite hierarchy selections that cannot preserve complete member paths also
produce an error. A nested subselect's `WHERE` default overridden by an enclosing
selection is currently unsupported; supported inner-axis restrictions remain active.

Calculated MDX-set previews keep database NULL, empty text and literal `(blank)`
as separate returned members. A report-zone placement is refused if its member
filter cannot represent the complete preview, including a NULL member.

Relative calculations such as `PrevMember`, `NextMember`, and nonzero `Lag` or
`Lead` need the complete member sequence of their hierarchy. A selection that
filters that hierarchy is refused because the referenced member may be missing.
Filters on other dimensions and `Lag(0)` remain supported. Nonzero relative
navigation combined with `TopCount` or `BottomCount` is also refused because
ranking can remove required members. Ordinary ranking remains supported.
Member positions come from the complete member list for your perspective;
missing reference cells stay blank. If that list is unavailable, capped, or
from a different deployment than the query, relative navigation is refused.
An explicitly empty
outer axis, including `Head(set, 0)`, returns no cells; an omitted axis still
allows a scalar result.

1. Open the Named Queries panel and select the **MDX Named Sets** kind.
2. Click **Add**. The dialog opens with a blank definition form.
3. Enter a **Name** (internal identifier, unique within the model).
4. Optionally enter a **Display name** (the label shown in BI tools) and a **Description**.
5. On the **List Rule** tab, select the list type — Fixed, Top N, Filtered, or Advanced MDX — and configure the type-specific fields.
6. Click **Preview** to see the resolved members (not available for Advanced MDX).
7. Click **Create**. The set is available to BI tools after the model is deployed.

### Using MDX Named Sets in BI tools

After deployment, MDX Named Sets appear in the XMLA metadata catalogue. In Excel, reference them with `CUBESET` and `CUBERANKEDMEMBER`; the Tessallite Excel plugin inserts these formulas in one click from the Report Builder panel.

If Excel or Power BI reports that the saved named-set catalogue is temporarily unavailable, retry the request. If a saved set cannot be resolved, refresh the connection and select a set from the current field list.

### How a calculated set follows your report

A set built with the Top N or Filtered rule is a saved query. When a PivotTable or a CUBESET formula uses it, Tessallite runs that query for the person viewing the report, with the report's own filters, and shows the members it returns. Nothing is frozen: **Refresh** on the rule tab only shows you the current members while you build the set, and Deploy publishes the definition, not a stored list of members. (Free-hand SQL is a rule for Tessallite Named Lists only, below.)

Ranking and thresholds use the same measure values as an ordinary report of the member and measure, including averages, calculations and closing balances. Explicit selections on another report axis constrain the ranking too. Excel median and percentile queries use the database's function; if it is unavailable, the report says: "Median and percentile are not supported by the database."

**Example.** "Top 2 customers by revenue" is placed on the rows of a PivotTable.

| Report filter | Members shown |
|---|---|
| None | The 2 customers with the highest revenue overall |
| Region = North | The 2 customers with the highest revenue in the North |

The ranking is worked out inside the filter, so a regional report shows that region's leaders, not the overall leaders filtered down. Row security applies as for any query: a person sees the leaders among the rows they are allowed to see. A set written by hand in MDX is evaluated as written.

---

## Tessallite Named Lists

A Tessallite Named List supplies member values to SQL clients such as JDBC, REST and DBeaver. Reference it as `@ListName` inside `IN` or `NOT IN`.

### Definition types

| Definition type | What it does | When to use |
|---|---|---|
| **Fixed Members** | Type values or paste comma-separated values. Use **Add empty text** or **Add SQL NULL** to include those members. Numeric keys retain their exact digits. | When the values are known and stable — e.g., a fixed set of country codes. |
| **Top N** | Ranks dimension members by a measure. Ties use ascending member value, with NULL last. | When the list should reflect the current ranking — e.g., top 10 accounts by revenue. |
| **Filtered** | Queries the source for dimension members matching filter conditions. | When membership is a rule — e.g., products in "Electronics" with stock above 100. |
| **Free-hand SQL** | You write a SQL query returning a single column of values. | When no built-in builder can express the logic. |

### How a calculated list gets its members

A calculated list (Top N, Filtered, Free-hand SQL) is a saved query. When you save the list, Tessallite writes the query its members come from. Every time someone uses the list, that query runs again for that person, under their own persona and row security, exactly like any other query. A model aggregate or pocket can answer it quickly; otherwise it runs at the source.

**Refresh** on the List Rule tab shows the members returned at the last refresh. **Preview** evaluates the list under the current persona and data restrictions.

SQL-list previews show each returned member once, including SQL NULL, empty text and literal text such as `(blank)` as separate members. The count and the 100-member preview limit are applied after duplicates are removed.

An incomplete or over-cap result is reported with a warning instead of a partial list. If a saved list's cap was smaller than the current setting, save and deploy the list again to use the larger cap.

**Example.** `@TopRegions` is "the 3 regions with the highest revenue". Revenue this month is North 50, South 40, East 30, West 10.

| Who uses `WHERE region IN (@TopRegions)` | Their access | Members they get |
|---|---|---|
| Finance analyst | All regions | North, South, East |
| West sales manager | Row security: West and East only | East, West (the top 3 of the regions they can see) |

The list is not a fixed set of names stored once; each person's ranking is worked out from what they are allowed to see. A change to the definition reaches users when the model is deployed.

### Limits

- Member values per list are capped by `NAMED_LIST_MEMBER_CAP` (default 1,000, ceiling 5,000). A list whose query returns more is refused — never silently truncated. An administrator who raises this limit must raise `FILTER_MEMBER_LIMIT` too (default 1,000), or a filter by a longer list is refused. See [Filters with many members](../concepts/known-limitations.md#filters-with-many-members).
- Free-hand SQL must return exactly one column (`SELECT *` is rejected) and must contain no DML keywords (INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, TRUNCATE, GRANT, REVOKE).

### Using a Tessallite Named List in SQL

Reference a list with `@ListName` inside an `IN` or `NOT IN` clause:

```sql
SELECT product_name, SUM(revenue)
FROM   sales
WHERE  channel IN (@ActiveChannels)
GROUP  BY product_name
```

The router uses authored values for a fixed list and evaluates a calculated list for the caller. Empty text matches `''`. A NULL member adds an `IS NULL` branch to `IN` and excludes NULL rows when used with `NOT IN`. Only `IN (...)` / `NOT IN (...)` positions are accepted; any other position is rejected with a clear error.

---

## Named Queries

A Named Query is a saved, named database question whose answer is a **whole table**. A modeller writes the question once, names it, and every user — in SQL, the Explorer, or a BI tool — asks for it with one line:

```sql
SELECT * FROM @top_three_transaction_cities;
```

Tessallite keeps a pre-computed copy of the answer table and serves it directly. If the copy is unavailable, or not allowed for a particular user, Tessallite quietly runs the original question live instead — so the answer is always correct, never stale-by-accident.

### Think of it as a named answer sheet

| Part | What it is |
|---|---|
| **Name** | The short reference used in SQL, like `@top_three_transaction_cities`. |
| **Definition** | The original question, written in SQL against the model (measures and dimensions), never against the raw database. |
| **Materialised result** | A real table Tessallite builds by running the definition, stored on the query target. |
| **Fallback** | If the stored table is not usable, Tessallite runs the definition live against the source instead. |

### Shape

A Named Query is one of two shapes, derived automatically at validate time:

| Shape | What it is | Example |
|---|---|---|
| **projection** | A row-slice: no `GROUP BY`, no aggregate in the projection. | `SELECT * FROM modely WHERE branch_id = '3279863'` |
| **aggregated** | A grouped summary with totals, counts, rankings. | `SELECT city_name, SUM(transaction_value) AS total FROM modely GROUP BY city_name ORDER BY total DESC LIMIT 3` |

The shape decides which existing security check Tessallite reuses when serving the stored table (see *Security* below).

### Creating a Named Query

1. Open the Named Queries panel and select the **Named Queries** kind, then click **Add** to open the editor.
2. **Write the definition.** SQL against the model's logical surface — the model slug plus its measures and dimensions — exactly like a pocket definition, never raw database SQL. Tessallite compiles it to whichever dialect is needed at refresh and query time, which is what keeps it portable across PostgreSQL, Redshift, and BigQuery.
3. **Validate.** The editor's Validate step checks the definition binds to the model, shows the derived output columns and shape, and checks the caps. Anything invalid is rejected with the reason — never silently stored.
4. **Name it.** Unique within the model, ignoring case, and not clashing with a model parameter or a Named List: all three share the `@` namespace.
5. **Save and deploy the model.** A Named Query only reaches users after the model is deployed. The published definition and its stored result stay available during draft edits — the editor shows a **pending-deploy** indicator when a change is waiting.
6. **Refresh** to build the answer table (the editor's Refresh button, or a schedule — see below). The editor shows the last-refreshed time and a **health badge** (fresh / stale / failed, with the server's reason).

You can also drive all of this through the model-service API under `/projects/{project_id}/models/{model_id}/named-queries` (`validate`, create, `PATCH`, `DELETE`, `POST /{id}/refresh`, `GET /{id}/refresh/runs`) — the editor calls exactly these endpoints.

Consumers see deployed Named Queries that bind over their persona. Modellers can read draft definitions, storage details and refresh diagnostics. A SQL reference uses the published name, ignoring letter case.

### Validation rules

- Use a single read-only `SELECT` statement. Enclose field names such as `"Last Update Date"` in double quotes.
- No other `@` placeholders (a Named Query inside a Named Query would never end).
- Use semantic model names in every clause. In particular, a `SELECT *`
  definition must order by the semantic name (for example, `ORDER BY "Sale
  Number"`), not the physical source-column name (`ORDER BY sale_id`). Physical
  names are not part of Named Query SQL and are not translated as a fallback.
- Output columns are capped by `named_query.max_columns` (default 200); the cap rejects at authoring time — it never silently truncates.

### Refreshing (building the answer table)

A Named Query does not materialise itself. A refresh builds the stored table:

1. Tessallite takes a per-query lock so only one refresh runs at a time.
2. It re-validates the definition against the current deployed model (this is also how a changed model is detected).
3. It compiles the definition to the target's dialect and builds the whole result table from scratch (full rebuild in v1).
4. It counts the rows and checks the row cap (`named_query.max_rows`, default 100,000; a per-query override is allowed). Over the cap, the table is dropped and the query is marked `failed` with `ROW_CAP_EXCEEDED` — rejected, never truncated.
5. It records the output-column manifest and stamps the build with the model version it was built for. Only then is the result marked `fresh`.

A refresh runs **manually** (the editor's Refresh button, or `POST /{id}/refresh`) or on a **schedule**: turn on *Refresh on a schedule* in the Named Query editor and enter a cron expression (equivalently `PUT /{id}/refresh/policy`). Use one fixed minute, such as `0 * * * *` for an hourly refresh. The Scheduler looks for due work once an hour, so a schedule with more than one run per hour is refused when you save it. One saved earlier keeps running, once an hour. The scheduler sweeps due policies automatically, so a materialised Named Query stays current without anyone clicking Refresh. Once the model is deployed, a successful refresh is immediately eligible to serve against that deployed definition when its freshness, binding, and security checks all pass.

#### Concurrency, routing, and cleanup

- A refresh holds a **per-query lock** and takes the shared **per-model definition lock** around artifact creation, run status, manifest, and freshness writes. Deploy, revert, import, and delete cannot clobber those snapshot-owned rows while a refresh is finalising.
- The refresh freezes the resolved **target and source connections at build start**. DDL, streaming, row counts, storage/catalogue reads, and oversized-result cleanup all use those frozen endpoints. Finalisation re-checks both bindings; a same-ID target or source repoint fails closed and leaves the artifact non-serving for a later rebuild.
- Model and project deletion capture a refreshed Named Query's physical identity before removing its metadata, then delete the Named Query family before its target rows and drain a qualified cleanup task after commit. A failed target drop remains retryable operator evidence. A table is dropped only on the database its last successful refresh wrote to: after the target or its connection is pointed at another database, or after a failed refresh, the old table is kept and named in the service log for manual cleanup, so a same-named table on the new database is never removed.

#### Import, clone, and revert

Import and clone paths mint fresh Named Query, artifact, and refresh-policy identities and rebind the physical table name to the destination model. Source physical names, manifests, active runs, build/version bindings, row counts, and source/target routing evidence are cleared; imported queries start **stale** and must refresh on the destination. A RESTORE/revert of the same model preserves the historical identity and table for a surviving query. If the restored snapshot removes a query, its old physical table is scheduled for cleanup before the metadata rows are replaced.

#### Health states

| State | Meaning | What serving does |
|---|---|---|
| **fresh** | The stored table matches the deployed definition. | Serve the stored table (when security allows). |
| **stale** | The definition or its inputs changed since the last build. | Fall back to running the definition live. |
| **failed** | The last refresh failed, with the reason recorded. | Fall back to live; if live also fails, a clear error is returned. |
| **invalidating** | A refresh is running or was interrupted. | Never serve; a new refresh re-picks it after the recovery window. |

A failed scheduled refresh is retried at the query's next scheduled run. An eligible stored result remains available, and the answer shows the last successful refresh and whether the latest attempt failed. Tessallite runs the definition live when the stored result is unavailable.

#### Fallback analytics

The editor's health area also shows the existing QueryLog timing and byte-cost
telemetry attributed to this Named Query: how many requests used the
materialised result, how many fell back to the source, and the recorded fallback
reasons. When fallback cost telemetry exists, the panel also shows its average
execution time and bytes processed; cache-hit sentinel rows are not included in
those averages. A sustained expensive fallback is labelled with a Named Query-owned
recommendation to repair, refresh, or adjust this query's materialisation. It
never recommends creating an aggregate copy; Named Queries and aggregates are
separate serving boundaries.

### Using a Named Query

From any SQL channel (JDBC, REST, the query panel, Explorer), the whole statement is the reference:

```sql
SELECT * FROM @branch_3279863;
SELECT * FROM @top_three_transaction_cities;
```

For JDBC, connect directly to the model. Its catalogue lists the published
`@Name` for each Named Query you can use:

- Modellers and holders of the Technical persona see every deployed Named Query.
- A user with one persona sees each Named Query that persona can run.
- A user with several personas names one when connecting, with the database name
  `WORKSPACE_SLUG/PROJECT_SLUG/MODEL_SLUG/PERSONA_SLUG`, and sees each Named
  Query that persona can run. Without a persona the catalogue lists none.

Replace any generated persona or collision names in saved SQL with the published
names.

**Just looking at the first few rows?** You can add a `LIMIT` (and an `OFFSET`) on the end, and Tessallite honours it:

```sql
SELECT * FROM @branch_3279863 LIMIT 20;
SELECT * FROM @branch_3279863 LIMIT 20 OFFSET 40;
```

If the definition has an `ORDER BY`, Tessallite uses that order before applying the reference's `OFFSET` and `LIMIT`. If the stored table cannot reproduce the definition's order, Tessallite runs the definition live.

This matters more than it looks. Database tools such as DBeaver, and Excel's "view data" button, quietly add a `LIMIT` to everything you preview — and some of them wrap the name in quotes as well. All of these mean the same thing and all of them work:

```sql
SELECT * FROM @branch_3279863 LIMIT 20;
SELECT * FROM @"branch_3279863";
SELECT * FROM "@branch_3279863" LIMIT 20;
```

Apart from those, the reference has to be the whole statement on its own. Picking out single columns, adding a `WHERE`, adding an `ORDER BY`, joining it to something else, or nesting it inside another query are all turned down with `NQ_UNSUPPORTED_SHAPE`.

Define the sort in the Named Query's SQL so every reference uses the same order.

**Tip:** if you want a filtered or reordered version of a Named Query, make it part of the Named Query's own definition and redeploy. That way everyone who uses the name gets the same governed answer.

Named Queries also appear as first-class tables in the **XMLA/DAX catalogue**, so Excel and Power BI users see each deployed Named Query as an `@name` table they can select (subject to the same persona visibility as the model's other tables).

| Error | What it means |
|---|---|
| `NQ_UNKNOWN_REFERENCE` | No Named Query with that name is deployed on the model. Check spelling, or deploy. |
| `NQ_WRONG_TYPE` | The name belongs to a Named List, not a Named Query. |
| `NQ_UNSUPPORTED_SHAPE` | The reference is not the exact whole-statement shape. |

### How serving decides: stored table or live?

When a user asks for `SELECT * FROM @name`, Tessallite uses the stored table if it is `fresh`, matches the deployed model version, meets freshness requirements, preserves the definition's order, and satisfies the user's security policy. Otherwise the definition runs through the ordinary query path, where a model aggregate or pocket can still answer it. The user's security context applies on both paths.

### Security: reused, never reinvented

Named Queries add no new security mechanism; they borrow the two already-hardened proofs, chosen by shape:

- **Projection shape** reuses the pocket rules: the stored table serves a row-security-filtered user only when the definition is a plain row-slice, every security column is in the manifest, and the same per-scan filter the live route would apply is injected on every read. Anything unproven falls back to live.
- **Aggregated shape** is more careful: pre-grouped numbers cannot be re-filtered afterwards without wrong answers, so a user with active row security gets the live path (re-aggregated under their own filter).
- **Personas.** The stored table is built for the whole model, with no persona. Tessallite plans the definition under the user's persona and compares the plan with the one the table was built from. If the persona changes nothing in this query, the stored table serves. If it does change something (a field list that removes one of the query's columns, a column restriction, a default filter), the definition runs live under that persona.

**Example: four personas, one Named Query.** `@north_payments` is `SELECT payment_id, amount FROM modely WHERE region = 'North'`.

| Persona | Its settings | Answered from |
|---|---|---|
| Finance | No field list, no filters | Stored table |
| Merchants desk | Field list of `payment_id`, `region`, `merchant` and both measures | Stored table: the list does not remove anything this query uses |
| Fees only | Field list without the `amount` measure | Live: `amount` is not on this persona's model, so the plan differs and the answer leaves `amount` out |
| East team | Default filter `region = 'East'` | Live: the filter is part of this persona's query, so the answer is narrowed to East (here, no rows) |

The rule is the one pocket tables follow: a stored copy answers only the queries it is exactly the answer to. A persona that would get a different answer is never shown the shared copy.

### Limits and caps

| Cap | Default | Enforced when | Behaviour |
|---|---|---|---|
| `named_query.max_columns` | 200 | Create / validate | Definition rejected, never truncated. |
| `named_query.max_rows` | 100,000 | Refresh (counted on the real result) | Table dropped, marked `failed` with `ROW_CAP_EXCEEDED`; serving falls back to live. |

Both can be overridden per Named Query (`column_cap` / `row_cap`). Clear an override and save to use the configured default. The discipline is always **reject, never truncate**: a truncated answer is a wrong answer.

### Worked scenarios

**A fixed slice of one branch.** `SELECT * FROM modely WHERE branch_id = '3279863'` (projection). After deploy and refresh, anyone — including a BI tool — runs `SELECT * FROM @branch_3279863`. A user whose row security allows only branch 4000001 gets the same rows they would by hand — no more.

**A top-three ranking on a schedule.** `SELECT city_name, SUM(transaction_value) AS total FROM modely GROUP BY city_name ORDER BY total DESC LIMIT 3` (aggregated), with a daily cron on its refresh policy. `SELECT * FROM @top_three_transaction_cities` serves the stored ranking; users with active row security get the live re-aggregation under their own filter.

**Source changes between refreshes.** A missed or failed refresh can leave the last valid result in use. The answer shows the last successful refresh and reports if the latest attempt failed. For example, if the overnight refresh failed, the prior result can still answer until it is invalidated. When a load pipeline reports a source update, the source answers while Tessallite rebuilds the stored result.

---

## Older than model data

A Named Query whose last refresh is earlier than the model's **Data refreshed** date shows **Older than model data** next to its refresh time. Its result table still serves; it reflects an older read of the source than the rest of the model. Refresh it when its consumers must agree with other reports. See [Model details](model-details.md#data-refreshed).

## Certification and governance

All three kinds share the same certification lifecycle and version history:

| Status | Meaning |
|---|---|
| **Draft** | Work in progress; visible to modellers only. |
| **Shared** | Available to all users but not yet certified. |
| **Certified** | Reviewed and approved for production use. |
| **Deprecated** | Scheduled for removal; a replacement may be named. |

Version history tracks definition changes, and impact analysis shows where each object is used across workbooks and dashboards. Each user sees the workbook use recorded under their own account; tenant administrators see it for every user. A user without modeller access sees and records the workbook use of a Named Set or Named List only when it is published and visible to their persona.

For a published MDX Named Set or Tessallite Named List, the History tab shows **Certify** and **Deprecate** according to the published certification. An administrator can certify a deprecated publication while the draft already shows Certified.

To withdraw a published MDX Named Set or Tessallite Named List, an administrator opens it in Model Builder and selects **Governance → Withdraw certification**. Confirming removes the set from the viewer catalogue immediately, even if a definition edit has already moved it to Draft in the editor. Any unsaved definition edits stay in the editor.

## Deploy semantics (why an edit does not change answers immediately)

Every one of these objects is part of the model's deployed snapshot, exactly like measures and dimensions. Editing a definition changes the **draft** model; queries keep using the last deployed definition until you deploy again. For Named Lists, refreshed members also only reach queries after a redeploy. For Named Queries, refreshes re-validate against the deployed model, so a refresh always builds what queries will actually use.

Once a Named Query is deleted, new requests for it are refused immediately, even if its ordered result is still stored. A new Named Query with the same name becomes available after deployment.

---

## Before you start

- You need a model open in Model Builder with the measures/dimensions your definitions reference, and modeller (or higher) access.
- Top N and Filtered lists need the ranking measure / queryable attributes to already exist.
- Named Queries need a query target configured to materialise; without one, refresh fails with a clear reason and serving always falls back to live.
- Nothing reaches users until the model is deployed. Refreshed Named List members still require a redeploy; a successful Named Query refresh is eligible immediately against the already-deployed definition when its serving gates pass.

---

## Tips

- Keep definitions against the model's logical surface, never a hard-coded database name — the object then survives export/import to a different source and rebuilds in the new dialect.
- Prefer short, specific names that say what the answer is (`@top_three_transaction_cities`, not `@query2`).
- Watch the health badge after a deploy that renamed a measure: refresh re-validates and marks the object failed with the reason, while serving falls back to live until you fix the definition.
- An empty answer is a valid answer: `SELECT * FROM @name` returning zero rows is not an error.

---

## Related

- [Configure Pocket Tables](configure-pocket-tables.html)
- [Configure Aggregates](configure-aggregates.html)
- [Configure Row Security](configure-row-security.html)
- [Column-Level Security](column-level-security.html)
- [Named List Parameterisation (MDX)](../integrations/named-list-parameterisation.html)
- [Deploy a Model](deploy-a-model.html)
- [KPIs](kpis.html)

## Source update events

A source update event invalidates affected materialised Named Queries and queues a full refresh. For example, after a load updates the customer table, a Named Query built from it runs live until its replacement succeeds. Freshness reports the invalidation and the last successful refresh. See [Report a Source Table Update](report-source-update.md).

---

← [Usage & Downstream Assets](usage-downstream-assets.md) | [Home](../index.md) | [KPIs →](kpis.md)
