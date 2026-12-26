---
title: "Scheduler Dependencies"
audience: modeller
area: modelling
updated: 2026-12-23
---

## Refresh order

Dependencies set the refresh order for aggregates in the same model. Each aggregate rebuilds from the model’s source data.

In **Rebuild all**, the scheduler rebuilds eligible aggregates in dependency order, then pocket tables and Named Queries. If an upstream refresh does not complete, its dependants are blocked for that batch and unrelated aggregates continue. Disabled and retired aggregates are skipped. A failed refresh is listed with a fixed message; the recorded reason, which can name source hosts and statements, is in Refresh History.

If the scheduler stops during a batch, completed refreshes remain in history. The scheduler reports interrupted and unstarted work without automatically repeating it. Check refresh history before starting another batch.

A scheduled sweep orders the aggregates that are due. When an upstream refresh fails or is still running, its dependants wait, an alert says so, and they resume in a later sweep after the upstream succeeds. For example, if A comes before B and B before C, a failed A holds both B and C. SLA retries follow the same rule. An upstream that is disabled or retired holds nothing. A manual rebuild of one aggregate runs at once.

## Manage dependencies

Open **Scheduler** in Model Builder and find **Dependency Chains**. Select an upstream and downstream aggregate and choose **Add**. The panel lists the dependencies and their execution order. To remove a dependency, use the remove button on its row.

Modellers can manage dependencies on models they can edit. Adding a dependency that would make a cycle is refused. Remove an existing dependency to resolve the cycle.

For example, select `sales_by_month` as Upstream and `sales_by_region` as Downstream. When both are due, the scheduler attempts the monthly rebuild first. Trying to add the reverse link creates a cycle and returns a conflict. Remove the original link before reversing the order.

## API reference

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/v1/scheduler/dependencies/{model_id}` | List the dependencies and execution order for the model. |
| POST | `/api/v1/scheduler/dependencies` | Add a dependency using upstream_aggregate_id and downstream_aggregate_id. |
| DELETE | `/api/v1/scheduler/dependencies/{dependency_id}` | Remove one dependency. |

---

## Related

- [Manage Aggregate Schedules](manage-aggregate-schedules.md)
- [Configure Aggregates](configure-aggregates.md)
- [Run a Refresh](run-a-refresh.md)

---

<- [Manage Aggregate Schedules](manage-aggregate-schedules.md) | [Home](../index.md) | [Use the AI Optimiser ->](use-the-ai-optimiser.md)
