---
title: "Predictive Aggregates"
audience: modeller
area: modelling
updated: 2026-12-15
---

Optimizer history, source statistics, predictive previews and lifecycle diagnostics require model authoring access. Read-only model viewers see an access notice; failed reads show an error rather than an empty history.

## What this covers

Predictive aggregates are aggregates Tessallite builds *before* any query is observed, using **source statistics** collected from the connected database. Tessallite collects row counts, distinct counts, null ratios, top-N values, and join selectivity, and shows them in the Statistics panel; the predictive *ranking today* is driven by grain **cardinality** — how far a candidate grain's distinct-value product reduces the fact's row count — while the other statistics are collected and displayed but not yet weighted into the score. This article explains the idea behind the predictor, the four moving parts the modeller controls (storage budget, eviction policy, approval gate, feedback loop), what each control actually does, and how predictive aggregates coexist with manual and demand-defined ones.

---

## The cold-start problem this solves

A freshly deployed model has no observed workload — no query log, no miss patterns, nothing for the demand-driven optimiser to learn from. The very first BI user therefore pays the full cold-path cost: a scan against the source, with no aggregate to short-circuit it. The demand optimiser only helps *after* a pattern of repeated queries has been seen, which is exactly what a brand-new model does not have yet.

Predictive aggregates close that gap. Instead of waiting for queries, Tessallite samples the source, ranks combined grains by how much query time they would save, and builds the best ones within the model's budget — so the first user already lands on a fast path.

**Source coverage.** Statistics collection, and with it automatic aggregate planning, runs on every supported source: PostgreSQL, BigQuery, Hadoop/Spark, Redshift, Snowflake, Databricks and SQL Server. PostgreSQL, BigQuery and Spark/Hive use their own catalogue probes (PostgreSQL `pg_stats`, BigQuery `__TABLES__` + `APPROX_*`, Spark `ANALYZE TABLE`). Redshift, Snowflake, Databricks and SQL Server read row counts from their own catalogue and column statistics from a bounded row sample, so their distinct counts are a lower bound on tables larger than the sample. A full `COUNT(*)` runs only where the catalogue has no row count and your administrator has enabled `OPTIMIZER_STATS_ALLOW_FULL_SCAN`; otherwise such a table (for example a view, an empty Redshift table, or a Databricks table never analysed with `ANALYZE TABLE ... COMPUTE STATISTICS`) shows why it has no row count, and no aggregate is planned from it.

---

## When to use predictive aggregates

Reach for predictive aggregates when:

- you are launching a **new model** and want it fast on day one, before any usage history exists;
- the model has a clear star shape (a fact table with low-cardinality dimensions) where coarse-grain roll-ups give large row reductions;
- you can afford a modest, bounded amount of target storage for speculative aggregates that the feedback sweep can later validate.

Groups without authored measures can also receive row-count candidates. Preview shows **Row count**, and approval keeps each candidate bound to its selected fact group. Counts and dimension-only questions can then use the same materialisation and refresh path.

They are less useful when the model is already mature (the demand optimiser has real miss data to act on) or when every dimension is near-unique (no grain gives a meaningful row reduction, so the scorer rejects them anyway).

---

## The four moving parts

### 1. Source statistics

Statistics are collected from each connected source and stored as:

- `source_statistics` — per-table row count, table size, and last-refresh timestamps
- `source_column_statistics` — per-column distinct count, null ratio, top-N values
- `source_join_statistics` — per-declared-join selectivity (rows out / rows in)

Probes lean on the database's own catalogue and approximate functions to stay cheap — `pg_stats` and small `TABLESAMPLE` reads on PostgreSQL, `INFORMATION_SCHEMA` and `APPROX_*` functions on BigQuery, `ANALYZE TABLE` summaries on Spark.

Modellers can inspect [Source Statistics](source-statistics.md). Only a tenant administrator can use **Recompute** on a supported source or change a table’s refresh cadence. If you lack that permission, ask a tenant administrator to collect the statistics or set the schedule.

Deploying a model does not collect statistics. If **Predictive** warns that statistics are missing, arrange collection for each source before previewing again. An empty plan after collection can mean that no candidate offers a saving.

If the model has never been deployed, the panel says *"Deploy the model to see predicted aggregates."* The optimiser plans from the deployed version only, so a draft change to tables, joins, fact groups or KPIs changes the predictions once it is deployed.

### 2. How candidates are chosen

Tessallite builds candidates from what the model declares, never from column names:

- Declared keys (primary, foreign and join keys) and columns with almost one value per row are never put in a predictive aggregate.
- Dimensions with few distinct values are combined into one aggregate instead of one aggregate each. "Tiny" dimensions (20 values or fewer by default) join first. A combined aggregate stops growing at 100,000 possible combinations.
- Dates come from the model's time hierarchies, with a month level preferred. An aggregate also carries the coarser levels of the same hierarchy (for example the year), which add no rows. Load timestamps and other dates are used only when queries ask for them.
- Each fact group is planned on its own.

Candidates are ranked by how much query time they would save. Before any query is recorded, Tessallite assumes that each small combination of a candidate's dimensions, and each deployed KPI, is asked equally often; once queries are recorded, the real workload replaces that assumption. A candidate that saves nothing beyond the aggregates already chosen is not built, so one combined aggregate takes the place of many single-flag ones.

The preview shows a **Score** (relative to the best candidate, 0 to 100), the **Workload share** (the share of the workload the aggregate would answer), the **Row reduction** (source rows divided by the aggregate's estimated rows, shown with a × suffix), the estimated rows and a short explanation.

**Which dimensions the scorer can use.** A grain is built only from dimensions that sit on a source column, because the scorer needs that column's distinct count. A dimension built on a user-defined attribute or an expression has no column statistics; the **Predictive** tab lists such dimensions in a note so you know why they never appear in a candidate. Build an aggregate on them by hand if you need one. Dimensions defined on the same source column share one canonical grain. The planner never counts that column twice, and queries using either dimension name use the same grain.

**Hierarchy-driven suggestions.** The suggestions card lists grains taken from your hierarchies. If you can create aggregates, each suggestion has a **Create aggregate** button that opens the manual aggregate dialog with that grain already filled in; choose the measures and target there.

### 3. Auto-build sweep (hourly cron)

An **hourly** background sweep (`predictive_build_sweep`) walks every active tenant and looks for models where:

- the model has a deployed version,
- aggregations are enabled,
- approval is **not** required (auto-approve mode — the default),
- the deployed version has not already been processed by the predictor.

For each match it scores the candidates, applies the storage budget, and builds the survivors through the same CTAS path that manual and demand aggregates use. Builds are tagged `creation_reason='predictive'` so they stay visually distinct in every panel.

Because the sweep is a cron, there is a delay of up to roughly an hour between statistics becoming available and the first predictive build. If a model is deployed before any statistics exist, the sweep leaves it open for reconsideration and re-checks it on the next tick once statistics land — it is not permanently skipped.

### 4. The feedback loop

A daily sweep (`predictive_feedback_sweep`, at the hour configured by `scheduler.predictive_feedback_hour`, on the half-hour) closes the loop:

- **Validate.** A predictive aggregate that earns at least `predictive.validation_min_hits` successful query hits inside the last `predictive.evaluation_window_days` is stamped `predictive_validated_at = now` and emits a `validated` lifecycle event. The `creation_reason` is intentionally **not** changed — a validated predictive aggregate keeps its `predictive` label.

Predictive aggregates follow the same [idle retirement rule](aggregate-lifecycle.md) as other aggregates. The scheduler uses the model's `scheduler.idle_retire_days` window and valid query use to decide when to retire an unprotected aggregate.

For example, two successful hits in seven days fall short of a three-hit validation threshold. That alone does not retire the aggregate.

In the panels, a predictive aggregate that has passed validation shows a green **Validated** badge, with a tooltip giving the date the feedback sweep confirmed it (*"Validated by feedback sweep on …"*). The badge is a plain-language signal that real query traffic has hit this speculative aggregate, so it has earned its place — useful when you are deciding what to keep under storage pressure. Because the badge sits *alongside* the origin tag rather than replacing it, a validated aggregate still reads as "predictive": it tells you both where the aggregate came from and that it is now proven.

## Storage budget

Each model carries a dual-axis budget, edited in the **Aggregates** panel under the **Predictive** tab:

| Setting | Default | Notes |
|---|---|---|
| `predictive_storage_budget_bytes` | unset (no byte cap) | Byte budget including existing predictive storage. |
| `predictive_storage_budget_count` | unset (no count cap) | Count limit including existing predictive aggregates. |

Either or both may be left unset. When **both** are unset, an unattended build creates at most five aggregates per run. The candidates it did not build are counted as skipped, and the build result says how many and how to build them (set a budget, or approve the candidates you want). The five-aggregate limit does not apply to an explicit selection. The selected candidates must still fit the current plan.

> **What the byte budget bounds.** Before selecting candidates, the build sweep queries all **active** predictive aggregates for the model and adds up their **measured** sizes. That running total is subtracted from the budget before any new candidate is considered, so the budget bounds the model's **total live predictive footprint** — not just one build batch. If a model already sits at its byte cap, a re-run of the sweep selects nothing new. The byte budget is a hard ceiling, so a row-count estimate is never used for a table that already exists: if any active predictive aggregate has no measured size, the sweep builds nothing and reports that storage usage is unknown; the next sweep tries again once the size has been measured (a refresh measures it). Candidates, which do not exist yet, are planned with an estimate (rows multiplied by a fixed per-row byte factor multiplied by measure count); the measurement after the build is what proves the budget holds. When idle retirement retires a predictive aggregate, its underlying physical table is dropped and its byte footprint is reclaimed — the next build sweep sees the freed headroom and may fill it with fresh candidates. The count axis works the same way: live predictive aggregate count is subtracted before new candidates are admitted. After a build, Tessallite measures the real size of every live predictive aggregate. If a byte budget is set and a size cannot be measured, compliance with the budget cannot be proved: the aggregates built in that run are retired and their tables dropped, the build is reported as failed, and the next sweep tries again.

---

If a refresh prevents byte-ceiling cleanup, the next build retries that cleanup before admitting candidates or reporting completion, even when no new candidates were found. While the refresh is still running, the build reports that budget compliance cannot be verified. Once the refresh finishes, cleanup can retire the excess predictive storage; its metadata is committed before its table is dropped.

## Eviction policy

The model's `predictive_eviction_policy` governs cap enforcement: when the model is at or above its `max_aggregates` cap and a new aggregate needs room, the policy chooses what to retire. Only **unprotected** active aggregates — predictive, demand, and manual ones whose protection is off — count toward the cap and can be retired to make room. Protected aggregates are outside the cap entirely (see [Configure Aggregates](configure-aggregates.md), *Protection and the aggregate limit*). Read each policy as a *kill-order rule* among unprotected aggregates:

| Policy | What actually happens |
|---|---|
| `predicted_first` | **All** predictive aggregates sort to the front of the kill order, validated or not — validation is ignored under this policy. Within that front group they are ranked by hit-rate, then recency, so the lowest-hit-rate predictive aggregate dies first. Demand and manual aggregates sit behind the whole predictive group. Use `validated_survives` instead if you want proven predictive aggregates to escape the front group. |
| `validated_survives` | Like `predicted_first`, but a *validated* predictive aggregate is pulled out of the predictive-first group and ranked alongside everything else by hit-rate and recency. Under sustained cap pressure a validated aggregate **can still be retired** if it has the lowest hit-rate of the survivors — the name means "validated survives *longer*", not "never". |
| `lru` | Retires the least-used aggregate first, across **all** origins, regardless of `creation_reason`. Usage is the number of queries the aggregate has actually served; the last refresh time (falling back to creation time) only breaks ties between aggregates with the same usage, and predictive origin is the final tie-breaker. An unprotected manual or demand aggregate that serves few queries can be evicted first under this policy. |
| `never_evict` | Disables cap enforcement: nothing is retired to make room, so a new aggregate simply lands over the cap. It does **not** refuse or fail new builds. |

> **Pitfall.** No eviction policy exempts an aggregate by its origin. Under `lru` in particular, an unprotected manual aggregate that serves few queries can be the first thing retired. To keep a specific aggregate, protect it (lock icon on its card). Protected aggregates do not use cap slots, so the cap does not bound them; retire protected aggregates yourself when they are no longer needed.

---

## Approval gate

Predictive approval is off by default. Select **Require my approval before building** and click **Save** to stop the hourly sweep from building predictions automatically. This setting does not stop manual builds, pattern-based demand sweeps or AI checks. See [Use the AI Optimiser](use-the-ai-optimiser.md) for the Smart Builder controls.

Open **Aggregates → Predictive** to preview the current plan. Review the scores, estimated rows and reasons. Select individual candidates and click **Build selected**, or choose **Build all under budget** for the budgeted set. If the plan changes, refresh the preview and select again.

For example, to try a single regional sales summary, enable predictive approval, preview the deployed model and select only the candidate for **Region** with **Revenue**. Click **Build selected** and check the build result.

## How predictive interacts with demand and manual

| Path | Trigger | Tag | Eviction |
|---|---|---|---|
| Manual | Modeller clicks **New** in the Aggregates panel | `creation_reason='manual'` | Starts protected, so outside the cap; once unprotected, subject to cap enforcement but not predictive-first |
| Demand (pattern-based sweep) | Repeat miss pattern | `creation_reason='demand'` | Subject to cap enforcement unless protected; retired when patterns shift |
| Predictive | Statistics-driven prediction, built automatically or by approval | `creation_reason='predictive'` | Predictive-first under most policies; validation extends its life |
| Workload | Training-mode capture (not in service) | `creation_reason='workload'` | n/a |

The query router treats all four identically at match time — the tag is purely for governance, eviction, and reporting.

---

## Settings reference

| Key | Resolves at | Default | Restart |
|---|---|---|---|
| `scheduler.predictive_feedback_hour` | system | `6` | yes |
| `predictive.evaluation_window_days` | model → system | `7` | no |
| `predictive.validation_min_hits` | model → system | `3` | no |

For the evaluation window and validation threshold, a model setting takes precedence over the system value. The system value supplies the default when the model has no override.

---

## Related

- [Configure Aggregates](configure-aggregates.md)
- [Aggregate Lifecycle](aggregate-lifecycle.md)
- [Cold-start Latency](cold-start-latency.md)
- [Aggregates (concept)](../concepts/aggregates.md)
- [Use the AI Optimiser](use-the-ai-optimiser.md)

---

← [Configure Aggregates](configure-aggregates.md) | [Home](../index.md) | [Aggregate Lifecycle →](aggregate-lifecycle.md)
