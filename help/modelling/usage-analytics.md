---
title: "Usage Analytics"
audience: modeller
area: modelling
updated: 2026-12-15
---

![Live Usage Analytics tab from Model Builder.](../assets/screencaps/usage-analytics-tab.png)

## Routing categories

Routing Breakdown reports Source, Raw detail, Aggregation, Pocket, Named Query, Composite query, and Short memory cache separately. A reused result counts only in Short memory cache. For composite answers with linked operand runs, those runs count under their own routes. Complex SQL split into internal requests counts once as a composite query. Metadata and discovery requests are excluded. Percentages use the total across the displayed categories.

## What this covers

Usage Analytics shows model-wide counts and rates. Viewers can inspect their own activity in Diagnostics. Modellers can see their models’ aggregate and pocket inventory and missed measures. Tenant administrators can see activity across users.

## What to look at first

| Metric | What it tells you |
|---|---|
| Query volume | Whether the model is actively used and when traffic peaks. |
| Aggregate hit rate | How often queries are served from aggregate tables instead of live source scans. |
| Avg response | How long users waited for an answer, on average, from the moment the query reached Tessallite (including sign-in checks and catalogue refresh in the gateway) until the answer was ready. Results reused from the cache are included with their real wait time. |
| Avg route execution | How long the query router spent running each query, on average. It starts after the gateway has done its own work and leaves out results reused from the cache, so it is not the full wait a user sees. |
| Named Query serves | How many queries a materialised Named Query answered. They have their own route count and contribute to the acceleration rate. |
| Acceleration savings | Accelerated queries count live aggregate and pocket executions in the selected period, even after retirement. Retired or disabled tables no longer contribute to savings or comparison coverage. Measured savings use source runs of the same query in the selected period. An estimate uses the query’s own pre-build baseline when no same-period source run exists. The estimate shows the baseline dates and how many accelerated runs it covers. Refresh time is subtracted and losses remain visible. Each basis has its own figure. Missing timing or comparison evidence is shown as Unknown. These figures count user queries: when Tessallite answers a complex SQL statement in parts (see [Query routing](../concepts/query-routing.md)), the parts are left out. An aggregate's card and its retirement row in the [aggregate lifecycle log](aggregate-lifecycle.md) value the aggregate itself and count those parts, so for the same period they can show a different saving, even a gain where this page shows a loss. |
| Top measures | Which business metrics are driving workload. |
| Top aggregates | Which acceleration objects are earning their storage and refresh cost. |
| Acceleration rate | The share of eligible queries served by an aggregate, a pocket or a materialised Named Query. Raw detail requests are excluded. Short memory cache hits add no accelerator hits. |
| Top missed measures | The measures most often requested by eligible source queries within the selected period. Each request can count once for each measure it uses. Anything already served from an aggregate or pocket is *not* counted here, so this list points straight at what is worth accelerating next. |
| Miss patterns | Repeated live queries that the optimizer may be able to accelerate. |

## How to use the tab

Start with the trend, then inspect the detail. A high query volume with a low aggregate hit rate usually means the model is valuable but under-accelerated. A low query volume with many aggregates suggests over-building or a model that has not been adopted. A few top measures dominating traffic should guide aggregate grains and refresh SLAs.

Usage Analytics is also useful after a deploy. Compare the post-deploy latency and hit-rate movement with the Model Health cold-start section. If a new model version caused more live routing, inspect query misses and aggregate validity.

## Common decisions

| Observation | Likely action |
|---|---|
| High live-route count on the same grain | Create or approve an aggregate for that grain. |
| Queries repeatedly filter to the same narrow subset | Consider a pocket table. |
| One aggregate has no hits over the evaluation window | Retire it or let the lifecycle policy remove it. |
| A newly deployed model is slower than the previous version | Check for aggregates still pending or disabled, definitions changed by deployment, and route badge reasons. A deployment rebuilds the affected aggregates, while unaffected builds can remain eligible. |

## Worked example — read the acceleration rate

Suppose 30 eligible queries use aggregates, 10 use pockets, 10 use materialised Named Queries and 50 read the source. The acceleration rate is 50%. Five more eligible requests answered from the short memory cache add five to the denominator and none to the accelerator hit count.

---

## Related

- [Configure Aggregates](configure-aggregates.md)
- [Predictive Aggregates](predictive-aggregates.md)
- [Aggregate Lifecycle](aggregate-lifecycle.md)
- [Live vs Aggregate](../querying/live-vs-aggregate.md)

---

← [Use the AI Optimiser](use-the-ai-optimiser.md) | [Home](../index.md) | [Configure Row Security →](configure-row-security.md)
