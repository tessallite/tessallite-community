---
title: "Freshness"
audience: analyst
area: querying
updated: 2026-12-24
---

## What this covers

How to ask for data of a given age or of a given moment, why Tessallite sometimes refuses an "as of" question, and why the same question can give two different answers on two different days.

---

## Ask for freshness

A question may state how fresh its answer must be. Through the REST query API (`POST /query-router/api/v1/execute`) add `requested_freshness`:

| Mode | Meaning |
|---|---|
| `{"mode": "CURRENT"}` (default) | The currently eligible answer under the configured refresh and reuse policy. It may use older saved data; it does not force a source read or impose a universal age limit. |
| `{"mode": "MAX_AGE", "max_age_seconds": 3600}` | Any saved result refreshed within the last hour may answer. |
| `{"mode": "AS_OF", "as_of": "2026-09-01T00:00:00Z"}` | Data exactly as of that moment. |

The same rule decides for every route — the result cache, aggregates, pockets, Named Query results and the source.

Only this query API accepts `requested_freshness`. The Excel add-in and the headless (integration) API always run with the default, `CURRENT`: they cannot ask for a maximum age or for data as of a past moment.

Use MAX_AGE when you need an explicit age bound. A saved result can be semantically exact for its recorded data and still be older than the source. Different sources do not automatically share a common observation time.

### When "as of" is refused

A live source query reads the source as it is now, so it cannot answer an `AS_OF` question. An `AS_OF` question is answered only by a saved result (aggregate, pocket or Named Query result) that **proves** it holds data as of exactly that moment.

A full refresh records such a moment when its source can read every table the refresh uses as of one past moment. BigQuery and Snowflake can do this for tables that keep their history; views and external tables cannot. The refresh takes the moment from the source's own clock when it starts, reads every table as of that moment, and records it with the new data. A refresh from another source, an incremental refresh, or a refresh that uses a table the source cannot read that way records no moment, and the saved result stops answering `AS_OF` questions until a later refresh records one.

When no saved result proves the moment, Tessallite refuses with `freshness_unprovable` instead of quietly returning today's data under yesterday's label. Ask for `CURRENT` when the eligible serving state is acceptable. A refresh timestamp alone never counts as proof.

---

## Why the same question can give a different answer

Two answers to the same question, asked at different times, can differ for four reasons. None of them is an error.

| What changed | Example | Where to look |
|---|---|---|
| **The data** | New transactions arrived, or a saved summary was refreshed between the two questions. | The freshness shown with the answer, and the model's refresh history. |
| **The model** | A modeller deployed a new version: a measure's formula or a join changed. | The model's version history. |
| **Your access** | Your persona or a row-security rule changed, so you now see more or fewer rows. | The persona shown beside the answer. |
| **The route** | One answer came from the source and the other from a saved summary of an earlier refresh. Both are exact for the data they hold. | The route shown with the answer; see [Live vs Aggregate](live-vs-aggregate.md). |

**Example.** On Monday, total sales for March is 1,200,000. On Tuesday it is 1,215,000. The model's query log shows Monday's answer came from a summary refreshed on Sunday, and Tuesday's from the source. Fifteen thousand of late March sales were loaded on Monday night. Ask with `MAX_AGE` to state how old an answer may be.

The administrator's [Query Log](../admin/query-log.md) lists each query with its time, user, route and duration.

---

## Related

- [Live vs Aggregate](live-vs-aggregate.md)
- [Exact Numbers from Every Route](../concepts/exact-numbers.md)
- [Query Routing](../concepts/query-routing.md)

## Source update events

A saved summary can still answer after a failed refresh. Its freshness indicator shows the time of the last successful refresh and reports the failed attempt.

A combined answer built from reused working tables also shows when the oldest working table was published. This is shown separately from the underlying data refresh time.

When a load pipeline reports a source table update, the affected stored results stop serving. For example, after a correction to the orders table, the freshness indicator says **Live after source update** and shows the last successful refresh while Tessallite rebuilds. A comparison can read one part from the source and another from a stored result. The indicator says when only part of the answer was live and pairs each reported invalidation with that stored result’s previous refresh. See [Report a Source Table Update](../modelling/report-source-update.md).

![A query result shows the Live source route, the time of the source update, and the last successful refresh.](../assets/screencaps/source-update-freshness.png)

---

← [Live vs Aggregate](live-vs-aggregate.md) | [Home](../index.md) | [Questions Across Fact Groups →](questions-across-fact-groups.md)
