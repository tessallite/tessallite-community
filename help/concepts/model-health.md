---
title: "Model Health"
audience: modeller
area: concepts
updated: 2026-12-17
---

![The Model Health tab after Re-check model, showing the alert summary, the check result and model information.](../assets/screencaps/model-health-tab.png)

## Reviewing schema changes

In Model Health, select individual unacknowledged schema changes or use Select all unacknowledged, then Acknowledge selected. Already acknowledged entries are excluded. Failed requests remain selected for retry. Acknowledgement records review; it does not repair source data or change the model. Adding a hierarchy level or user-defined attribute alone is a model edit, not source-schema drift.

When the same source table is used more than once in a model, schema checks update the recorded columns for each use separately. Once those records are updated, unchanged columns are not reported again. Earlier drift entries remain in the history and can be reviewed and acknowledged.

Every project reader sees the schema change history; only modelers see the selection and acknowledge controls.

## Live model differs from deployed

When the model has unsaved changes or saved versions that are not deployed, a notice at the top of Model Health names the deployed version and counts both. Reports, BI tools and Excel keep using the deployed version until you deploy.

## Open alerts in the header

The warning icon in the Model Builder header shows the number of open model alerts. Select it to open Model Health.

Modellers can dismiss an alert or select **Re-check model**. Model Health shows
the reason if the service refuses either action. Diagnostics cover the whole
model within your access. Modellers can see structurally invalid dimensions
and measures in **Invalid objects** regardless of the **View as** selection.

## What this covers

This article explains the Model Builder's Health tab: what it checks, the three severity levels, each specific issue and how to resolve it, and when health checks run.

---

## What model health means

The Health tab is a diagnostic panel inside the Model Builder. It runs a set of structural checks against the model definition and surfaces issues that would prevent correct query routing or aggregate building. Health checks are not runtime monitors — they inspect the model definition itself, not live query traffic.

An issue in the Health tab means something in the model configuration is inconsistent with the current state of the source schema, or the model is structurally incomplete. Until those issues are resolved, the affected parts of the model will not function correctly.

---

## Severity levels

| Severity | Effect | Action required |
|---|---|---|
| Error | Blocks aggregate builds or prevents correct routing for affected objects. | Required before aggregate builds will run or routing will be reliable. |
| Warning | Routing may be degraded — some queries may fall through to raw data more often than expected. | Recommended. |
| Info | Advisory only. No functional impact. | Optional. |

---

## Common issues and how to resolve them

### Join column not found

**Severity: Error**

A column referenced in a join definition no longer exists in the source schema. This happens when the source has been modified since the model was last synced.

To resolve: open the join in the Model Builder Drawer, update the left or right column to a column that currently exists in the source, and save. If the join is no longer valid, remove it entirely. Then run a schema sync to confirm the model is consistent with the current source.

### Measure column not numeric

**Severity: Error**

A measure is defined using an aggregation function (SUM, AVG, MIN, MAX) that requires a numeric column, but the selected source column has a text or boolean type.

To resolve: open the measure definition in the Drawer and either select a numeric source column or change the aggregation type to COUNT or COUNT DISTINCT.

### Fact table missing

**Severity: Error**

The model has multiple tables but its fact population is incomplete. A
single-table model is implicitly fact. Each canonical fact occurrence needs
one owner FactGroup; several linked facts may share that group. FactGroups do
not store anchors or join paths.

Check the transaction tables' `fact` classification, group membership and
declared relationships. Do not create a separate group solely because another
fact table is present.

### Schema drift detected

**Severity: Error**

A source table's schema has changed since the model was last synced. Tessallite detected the drift during a scheduled schema sync.

To resolve: open the Model Builder and run a schema sync from the table's context menu. After syncing, review dimensions and joins that reference the changed table — any that reference a removed column will appear as additional errors.

Running a schema sync only refreshes the available column list. You must manually update any dimension, measure, or join definitions that reference columns that no longer exist.

### What Re-check covers

**Re-check model** reruns structural validation, probes for missing source
tables, and reports unresolved hierarchy issues, failed pockets, and
unacknowledged schema changes. The panel displays these counts and the latest
recorded drift time. If the source check is incomplete, the panel reports how many
tables it could check. A table also counts as not checked when another check of
it ran at the same time and the source gave the two checks different answers;
run **Re-check model** again to settle it. A table removed from
the source is reported once, even after you acknowledge it, until the source
has the table again. Data quality rules run when added and retain their recorded outcomes here.

### Aggregate refresh overdue

**Severity: Warning**

An aggregate has not been refreshed within the expected window defined by its refresh schedule. Queries may be served from stale data or may fall through to raw data.

To resolve: open the Scheduler job log for the model and look for the failed or skipped refresh job. Fix the underlying cause and trigger a manual refresh from the Model Builder.

### Aggregate build failed

**Severity: Warning**

The optimiser tried to build an aggregate for a query pattern and the build failed. The alert names the grain and the error, and stays until you resolve or dismiss it; if the same build fails again, its count goes up instead of adding a new alert. Check the message (for example a missing permission on the target, or a source error), correct the cause, and the next optimiser run tries again.

### Disabled aggregates

**Severity: Warning**

An aggregate is a pre-computed table that makes queries faster. When something it was built on is removed from the model (a measure, a grouping field, a join or a table), the aggregate no longer fits the model. Tessallite switches it off: it answers no query and is not rebuilt. Queries are answered from the source or from another aggregate, with the same numbers.

The **Disabled aggregates** section appears only when the model has such an aggregate. Each row names the aggregate, gives the reason and says what to do.

This is a warning about speed, never about correctness. The model stays valid: you can save and deploy it, and no validity check looks at aggregates.

To resolve, do one of these:

- **Delete it.** Open the **Aggregates** panel and delete the aggregate. Use this when the change to the model was intended.
- **Make it valid.** Correct the model so that what the reason names exists again, for example add the join or the measure back. The aggregate returns to service by itself and is rebuilt.

If you do nothing, the aggregate leaves in the normal way: it is retired when the model is next deployed if it still does not fit (a protected aggregate, or one you created by hand, is kept so that you can decide), and the rules that retire unused aggregates apply to it like to any other. The optimiser ignores it meanwhile, so it never stands in the way of a new aggregate.

An aggregate you switched off yourself is not listed here.

### Shared calculations and composite measures

**Severity: Warning. Blocks Save and Deploy of the model.**

A shared calculation is defined once for a project and computed from measures of one or several models. A composite measure is a shared calculation that appears as a measure of one model. Each is built from other measures, and each of those must sit on a table of its fact group.

The **Shared calculations and composite measures** section lists the ones that cannot be computed from the model as it is. Each row says whether it is a composite measure or a shared calculation, names it and says how to repair it. A composite measure is listed in its own model. A shared calculation that is not a composite measure is listed in every model it is computed from.

Worked example: a composite measure adds *units* and *weight*, and *weight* sits on a lookup table of the fact group *Orders*. Someone takes the lookup table out of *Orders* and confirms the warning. The section now lists the composite measure with the text "Add the table back to the fact group, or change the composite measure so that it no longer uses that measure."

What it means for users: nothing changes for them. A model with such a fault cannot be saved as a version or deployed, so the deployed version keeps the definition it was deployed with and reports keep their answers.

To resolve: follow the text on the row. Usually that is adding the table back to the fact group, after which the entry disappears by itself, or editing the calculation so that it no longer uses that measure. See [Fact Groups and Drill-Across](../modelling/fact-groups-and-drill-across.md).

### Dimension with no queries

**Severity: Info**

A dimension exists in the model but has not appeared in any query within the usage window. The dimension is valid but may be unused. Consider whether it is needed, or whether users are accessing the data through a different name.

### Join population health

The **Join population health** section shows the deploy-time evidence for each
declared join and the model rollup: **OK**, **WARNING**, or **BLOCKED**. A
warning means a join can filter or multiply rows and needs modeller attention;
blocked means the measured effect is above the configured system threshold or
the join is not declared safely. A measured policy blocker prevents deployment
until the modeller declares the population role accurately or fixes the
join/source data. `preserve_base_rows` remains warning-only; unavailable,
failed, timed-out, budget-exhausted, and validation-off checks never block.
The per-model rollup may be unevaluated while a measured blocker still blocks,
because enforcement is per join rather than hidden by another unmeasured row.

The table uses translated join type and participation labels, shows the
measured classification (**Filtering**, **Multiplying**, or **Neutral**), and
shows **Unavailable** when no classification was recorded. A row marked
**Stale — redeploy to recheck** has no current deploy evidence; an error or
empty state tells you whether the health request failed or no joins have been
measured yet. The check is not guessed from a column name and it is not run for
every query. It uses the last deploy's source measurement and key metadata. If
a join's type, columns, or population participation changes, the row is marked
stale; deploy the model again to refresh the evidence. Change the declaration in
the Joins panel only after confirming whether the join is population-defining,
preserves base rows, or is enrichment-only.

---

## Query routing metrics

The Model Health panel has a separate **Query routing** section. Unlike the structural health checks above — which inspect the model *definition* — this section reports on **live query traffic**, so it answers a different question: are the model's speed-up tables actually earning their keep? Pick a window (**Last 24 hours**, **Last 7 days**, or **Last 30 days**) and it shows:

- **Acceleration rate** — the share of queries served from an aggregate, a pocket or a materialised Named Query instead of going all the way to the source. Higher is better: it means more queries took the fast path. It is a statistic for you to read; Tessallite does not use it to decide when to refresh or remove an aggregate or pocket.
- **Total queries**, broken down into **Aggregate hits**, **Pocket hits**, and **Source queries** — where each query was actually served. When a materialised Named Query answered queries, a **Named Query serves** count appears as well; those queries are not counted as source queries.
- **Query bytes avoided before refresh costs** compares bytes reported for matching query runs. Same-period measurements and dated pre-build estimates are shown separately. Refresh scan bytes are unavailable.
- **Hourly query volume** — a simple chart of traffic across the window.
- When pockets are in use, a **Pocket savings** block adds **Pocket hit rate** (the share of all queries in the window that a pocket served), **Pocket storage**, **Time saved**, and **Evictions (24h)**. Pocket time savings use comparable runs of the same query and subtract refresh time. The pre-build estimate shows its dates and coverage.
- Below it, **Most used pockets** lists up to five pockets with their status, hit count and last use. The hit counts are lifetime totals. Pocket lists, rebuild details and savings are available to modellers for their models. Overdue rebuild schedules use each enabled policy and the configured grace period.

**How to read it.** A *low* acceleration rate together with a *high* source-query count is the signal to act: queries are not matching any aggregate. That is a cue to look at the [AI Optimiser](../modelling/use-the-ai-optimiser.md) or to add an aggregate for the shapes people actually run. If the section says **"No queries recorded in this window"**, the model simply has not been queried in that period — not a problem, just no data to show yet.

---

## Aggregate health

The **Aggregate health** section gives you a one-glance count of how your model's speed-up tables (aggregates) are doing. Every aggregate is one of two things:

- **Healthy** — it is *active* (serving queries) or *disabled* (intentionally paused but still built). These are the aggregates that can actually accelerate a query.
- **Unhealthy** — it is not serving queries right now. There are three flavours:
  - **Pending rebuild** — the aggregate's definition exists but its table still needs to be built. The most common reason is that the model was **imported, reseeded, or refreshed from a bundle**: an imported aggregate's stored table belongs to the *source* model, so Tessallite sets it aside as *pending* and rebuilds it against this model's own target before it is allowed to serve a query. This is deliberate, not data loss.
  - **Invalid** — the aggregate's grain or a measure it depends on no longer matches the model (for example a dimension was removed). It needs a definition fix before it can rebuild.
  - **Retired** — the aggregate was decommissioned. Its definition is kept for history, and its physical table is **dropped immediately** when it retires so it no longer takes up storage.

**Why "pending" matters.** Right after an import or refresh you may see the active count drop and a batch of aggregates sit in **Pending rebuild**, with an information alert in the Alerts section. The aggregates are not gone. Tessallite **kicks off the rebuild straight away** after an import or reseed, so the wait is short; the scheduled refresh sweep also rebuilds any stragglers automatically (promoting them back to *active*), and you can rebuild one yourself from the **Aggregates** drawer with **Rebuild now**. The AI Optimiser also treats an unhealthy aggregate as *not covering* its grain, so it will happily propose a fresh replacement rather than assuming the broken one is doing the job.

**How many aggregates a model keeps.** A model has a **maximum aggregates** hard cap (set in the Model Builder's **Aggregates → Predictive** controls). Protected aggregates are not counted toward the cap and are never removed by it. When the number of healthy unprotected aggregates would exceed the cap, the *When full* rule removes the lowest-value unprotected ones first. Raising the cap lets the model keep more speed-up tables; lowering it keeps storage tight.

---

## How to navigate to an issue

Each row in the Health tab identifies the affected object by name and type. Click a row to jump directly to that object in the Canvas. The object will be selected and the Drawer will open with its full definition, ready to edit.

---

## When health checks run

- After you save any change to the model definition.
- After a scheduled schema sync completes (by default, once per day).
- After an aggregate refresh job completes or fails.
- On demand, by selecting **Re-check model** at the top of Model Health.

---

## Related

- [Query routing](query-routing.md)
- [Roles and permissions](roles-and-permissions.md)
- [View diagnostics](../modelling/view-diagnostics.md)
- [Aggregates](aggregates.md)

---

← [Known Limitations](known-limitations.md) | [Home](../index.md) | [Roles and Permissions →](roles-and-permissions.md)
