---
title: "Aggregate Lifecycle"
audience: modeller
area: modelling
updated: 2026-12-15
---

Optimizer history, source statistics, predictive previews and lifecycle diagnostics require model authoring access. Read-only model viewers see an access notice; failed reads show an error rather than an empty history.

## What this covers

The **Aggregate Lifecycle** panel shows recorded events for the current model. Check the event and reason to see why a prediction was validated or a summary retired. For individual rebuilds, open History on the aggregate card.

---

## Opening the panel

Click the **Aggregate Lifecycle** icon (clock face) in the Toolbelt of Model Builder. The panel opens in the right drawer.

The panel is read-only — it surfaces what happened, it does not change anything.

---

## Event types

Every row carries a chip-coloured event type:

| Event | Emitted by | Meaning |
|---|---|---|
| `created` | Model service / optimiser / predictor | The aggregate definition was inserted. The `reason` field discriminates `manual` / `demand` / `predictive` / `workload`. When the optimiser built it by rolling up an aggregate it replaces, the payload carries `rolled_up_from` (that aggregate's id). |
| `approved` | Predictive approval | A user approved a predicted aggregate. |
| `refresh_failed` | Refresh | The refresh reported an error. Check the aggregate card’s History for individual run outcomes. |
| `validated` | Predictor feedback sweep | A predictive aggregate hit the threshold (`predictive.validation_min_hits` queries within `predictive.evaluation_window_days`) and is now considered useful. Payload carries `hit_count` and `window_start`. |
| `retired_unused` | Historical records | An earlier predictive feedback sweep retired the aggregate before the common idle rule applied to predictive aggregates. |
| `retired_idle` | Scheduler idle sweep | No query valid for the deployed model used the aggregate for `scheduler.idle_retire_days` (400 by default). Protected aggregates are skipped. Manual aggregates start protected. Probes and cache re-serves do not count as use, a query that used a field the deployed model now flags invalid does not count either, and an aggregate disabled because it no longer fits the model has no valid use. The **Detail** column shows its measured saving (see [Saving figures](#saving-figures)): with no use at all it is the refresh time as a loss, so zero or negative. Only aggregates at least that many days old are considered. Use is read from the query log, which keeps **Query log retention** days (90 by default), so use older than that is not seen: an aggregate a yearly report used eight months ago can retire. When the report runs again, its query misses, and the optimiser proposes the aggregate again from that miss. |
| `value_predicted` | Optimiser sweep | The optimiser built the aggregate from recorded demand. Payload carries `predicted_ms_per_day` and, for a merge or split, `replaces` (the aggregates it replaces, retired with reason `replaced` once it is built). The **Detail** column shows its estimated saving (see [Saving figures](#saving-figures)). |
| `retired` | Model service, optimiser or scheduler | The aggregate was retired. Check the reason, for example replacement to make room for another summary. |

---

## Filtering

The **Event** dropdown above the table filters the list to a single event type. Default is "All events".

To filter by a specific aggregate, navigate to that aggregate's card in the Aggregates panel and use the per-aggregate timeline view (separate from this model-wide log).

---

## Columns

| Column | Source |
|---|---|
| **When** | Event timestamp (UTC). |
| **Event** | Chip-coloured type — see table above. |
| **Aggregate** | Short form of the aggregate id (last 8 hex chars). Hover for the full UUID. |
| **Reason** | Free-form discriminator from the emitter — for example `feedback_sweep`, `predictive`, `lru`, `manual`. |
| **Detail** | Event details, when available. For example, a validation record shows the hit count and the start of the evaluation window. |

---

## Saving figures

Some rows show a saving above the payload. The figure is time per day, after the aggregate's refresh time, and it is labelled with how it was obtained:

- **Estimated saving** (on a `value_predicted` row: a new aggregate, or the one that replaced others in a merge or prune). Before the build, the optimiser recorded how long each query it was built for took on its old route. The figure is the time those queries have saved on the new aggregate since the build, less every refresh of it, the build included, divided by the days since the build (at least one day, at most the evaluation window). The row says how many queries the comparison covers and when their times were taken.
- **Measured saving** (on a retirement row). The time the aggregate saved, compared with source runs of the same queries in the same period, less its refresh time. It counts every run the aggregate served, including the parts of a complex SQL statement (see [Query routing](../concepts/query-routing.md)). [Usage Analytics](usage-analytics.md) counts user queries only, so its saving for the same period can differ, even in sign. Example: in one week a user query and one part of a complex statement each take 1.0 s on the source and 0.1 s on the aggregate, and its refreshes take 1.2 s. Usage Analytics shows 0.9 s - 1.2 s = -0.3 s; this row counts 1.8 s - 1.2 s = +0.6 s for the week.
- **Saving not measured** (on a retirement row). The aggregate served queries in the period, but none of them ran from the source in the same period, so there is no time to compare with. No figure is shown, rather than a zero.

A negative figure is shown as negative: the aggregate cost more refresh time than it saved. The figures are approximate. Measured and estimated figures are never added together.

Once the evaluation window of a build has passed (`predictive.evaluation_window_days`), its estimated figure is recorded with the row and no longer changes, even after the query history it was computed from or the aggregate itself has been purged.

**Example.** An aggregate is built for 3 queries that each took 1.0 s on the source. In its first day they run 10 times each at 0.1 s, and the build took 30 s. Saved: 3 x 10 x 0.9 s = 27 s, less 30 s of build: the row shows *Estimated saving: -3.0 s per day*. After seven days of the same use, with the build and six daily refreshes of 5 s, it shows (7 x 27 s - 60 s) / 7 = *18.4 s per day*. A newly built aggregate often starts negative because its build counts against its first day.

---

## Predictive validation

When the feedback sweep validates a predictive aggregate, the panel shows two changes side by side:

- A `validated` event row appears with `reason=feedback_sweep`.
- The aggregate's `creation_reason` stays as `predictive` — it does **not** flip to `workload` or `demand`.

This is intentional. The validation event records that the aggregate has earned its keep, but the *origin* (predictor) is preserved so eviction policies (`validated_survives`, `predicted_first`) can still distinguish predictive aggregates from demand-defined ones.

---

## API

The panel reads from `GET /api/v1/models/{model_id}/aggregates/lifecycle`:

| Query param | Meaning |
|---|---|
| `event_type` | Filter to one event type. |
| `aggregate_id` | Filter to a single aggregate. |
| `limit` | Cap the number of rows returned (default 200). |

Events are ordered newest-first by `occurred_at`.

---

## Related

- [Predictive Aggregates](predictive-aggregates.md)
- [Cold-start Latency](cold-start-latency.md)
- [Configure Aggregates](configure-aggregates.md)
- [Aggregates (concept)](../concepts/aggregates.md)

## Source update events

A source update invalidates the affected aggregates and queues a full rebuild. For example, a correction to last quarter’s orders is picked up even if it falls outside an incremental refresh window. Answers use the source until the full rebuild succeeds. See [Report a Source Table Update](report-source-update.md).

---

← [Predictive Aggregates](predictive-aggregates.md) | [Home](../index.md) | [Cold-start Latency →](cold-start-latency.md)
