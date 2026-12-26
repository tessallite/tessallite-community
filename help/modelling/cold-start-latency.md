---
title: "Cold-start Latency"
audience: modeller
area: modelling
updated: 2026-04-25
---

## What this covers

Every deploy resets the warm cache. The **Cold-start Latency** dashboard, on the **Model Health** tab, lets the modeller see exactly what happens to query latency in the seconds and minutes after a deploy — whether predictive aggregates absorbed the first BI users, or whether queries fell through to the source.

---

## Where it lives

Open Model Builder → **Model Health** tab → **Cold-start latency** section. It sits between *Model information* and *Model alerts*.

The section is empty until the model has been deployed at least once.

---

## What you see

### Stat cards

| Card | Meaning |
|---|---|
| **Deployed** | Timestamp of the most recent deploy. |
| **Samples** | The number of queries observed since that deploy, excluding probes and cache hits, capped by the configured `sample_size` (default 20). |
| **Median (post-deploy)** | Median execution time across the sampled queries. |
| **P95 (post-deploy)** | 95th-percentile execution time across the sampled queries. |
| **Baseline median (Nd before)** | Median execution time across the N days of queries *before* the deploy (default 14). The bar to compare against. |

### The chart

An inline SVG bar chart, one bar per sample in deploy order:

- **Route legend** — aggregate, pocket, stored Named Query, source, and any other recorded routes have their own labels.
- **Dashed red horizontal line** — `baseline_median_ms`. Bars below the line ran faster than the pre-deploy median; bars above ran slower.

Each bar has a label with its sequence, execution time, and recorded route.

---

## How to read it

A healthy post-deploy chart looks like:

- Many of the first queries use an accelerated route.
- Bar heights at or below the dashed line (no regression versus pre-deploy).
- Clear convergence — even the first bars are not orders of magnitude taller than later ones.

A predictive-aggregate misfire looks like:

- Many of the first queries use the source route.
- Bar heights well above the dashed line.
- Missing `created` events for the predicted candidates in **Aggregate Lifecycle**. The optimizer run log can explain build failures.

A capacity issue looks like:

- Accelerated queries above the dashed line took longer than the pre-deploy median. Inspect those queries before attributing the change to a source or summary.

---

## API

The section reads from `GET /api/v1/models/{model_id}/cold-start`:

| Query param | Default | Meaning |
|---|---|---|
| `sample_size` | `20` | Cap on the number of post-deploy queries to render. |
| `baseline_days` | `14` | Window of pre-deploy queries used to compute the baseline median. |

The endpoint reads `Model.last_deployed_at` and joins against `query_logs.created_at`. Pre-deploy percentile is computed inline (median + p95) on at most 2,000 rows from the baseline window.

---

## When the section is empty

- *"Model has not been deployed yet"* — `Model.last_deployed_at` is null. Deploy the model and revisit.
- *"No queries observed since the last deploy"* — the model is deployed but nobody has issued a query yet.

---

## Related

- [Predictive Aggregates](predictive-aggregates.md)
- [Aggregate Lifecycle](aggregate-lifecycle.md)
- [Model Health (concept)](../concepts/model-health.md)
- [View Diagnostics](view-diagnostics.md)

---

← [Aggregate Lifecycle](aggregate-lifecycle.md) | [Home](../index.md) | [Configure Pocket Tables →](configure-pocket-tables.md)
