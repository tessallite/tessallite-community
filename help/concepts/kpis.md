---
title: "KPIs (Key Performance Indicators)"
audience: modeller
area: concepts
updated: 2026-10-31
---

## What this covers

KPIs track how well your organisation is meeting its business objectives. Each KPI uses an **expression** written in the KPI formula language to compute a value, then compares that value against a **target** using **threshold bands** that produce a traffic-light status. This article explains what KPIs are, the expression system, KPI types, thresholds, time intelligence, the scorecard, snapshots, governance, and integrations.

## How KPIs work

A KPI is a named metric definition stored within a semantic model. It uses a formula expression to derive a numeric value from one or more measures, then evaluates that value against configurable threshold bands to produce a status (good, warning, poor) and detects a trend direction (improving, stable, declining).

### Expression system

KPIs are defined using a formula language with 21 built-in functions. The expression is compiled to SQL and executed against the source database via the query-router.

**Core functions:**

| Function | Description | Example |
|---|---|---|
| `measure("Name")` | Reference a model measure. | `measure("Revenue")` |
| `kpi("Name")` | Reference another KPI's value. | `kpi("Margin %")` |
| `literal(n)` | A constant number. | `literal(100)` |
| `safe_div(a, b)` | Division returning NULL when b is zero. | `safe_div(measure("Revenue"), measure("Cost"))` |
| `div(a, b, fallback)` | Division with a fallback value. | `div(measure("A"), measure("B"), 0)` |
| `coalesce(a, b, ...)` | First non-NULL value. | `coalesce(measure("A"), literal(0))` |
| `if_then_else(c, t, f)` | `t` when the condition holds, otherwise `f`. The condition is a comparison (`=`, `<>`, `<`, `<=`, `>`, `>=`) or a number that holds when it is not zero. When the condition is empty (NULL), `f` is chosen. | `if_then_else(measure("Margin") >= literal(0.2), literal(1), literal(0))` |
| `abs(x)` | Absolute value. | `abs(measure("Variance"))` |
| `round(x, d)` | Round to d decimal places. | `round(measure("Rate"), literal(2))` |
| `min_of(a, b)` | Smaller of two values. | `min_of(measure("A"), measure("B"))` |
| `max_of(a, b)` | Larger of two values. | `max_of(measure("A"), measure("B"))` |

**Time intelligence functions:**

| Function | Description |
|---|---|
| `prior_period(expr, grain)` | Same expression from the prior period (year, quarter, month, week). |
| `period_to_date(expr, grain)` | Cumulative value from period start (YTD, QTD, MTD, WTD). |
| `moving_avg(expr, n, grain)` | Rolling average over n periods. |
| `trailing_sum(expr, n, grain)` | Rolling sum over n periods. |
| `lag(expr, n, grain)` | Value from n periods ago. |
| `lead(expr, n, grain)` | Value from n periods ahead. |
| `pct_change(expr, grain)` | Percentage change from prior period. |
| `cagr(expr, n)` | Compound annual growth rate over n years. |
| `fiscal_period_to_date(expr, grain)` | Period-to-date using fiscal calendar. |

Arithmetic operators (`+`, `-`, `*`) and parentheses are supported. Use `safe_div` or `div` to divide; a bare `/` is refused. Comparison operators (`=`, `<>`, `<`, `<=`, `>`, `>=`) are allowed only as the condition of `if_then_else`. A comparison sets two numbers or two quoted texts against each other; quoted text compared with a number is refused, so write the number without quotes. Expressions are validated live in the wizard before saving.

**Calendar windows.** `moving_avg` and `trailing_sum` select n calendar periods, including the whole current period. On 15 May, a three-month window covers March, April and May, including later-dated rows within May. An explicit time-window end selects the ending period and limits the rows included; a to-date range remains limited to its end day. The authored start also limits the population. Prior-period and growth comparisons shift the authored window as a whole.

- **One source date per evaluation.** Tessallite reads the reference date once through the governed query router, using the source connection's configured time zone or its database default. Every period query and prior-period target reuses that date. An evaluation that crosses midnight keeps its original reference date. The application server's clock does not choose the day.
- **Empty periods stay inside the selected window.** A moving average skips NULL period values; it does not substitute zero or reach into an older populated period. If all selected periods have no value, the result is empty. A three-period average can therefore use fewer than three values.

### KPI types

The wizard offers six KPI type presets that generate the appropriate expression:

| Type | Description | Generated expression pattern |
|---|---|---|
| Simple measure | Track a single measure against a target. | `measure("Revenue")` |
| Ratio | Divide one measure by another. | `safe_div(measure("Revenue"), measure("Cost"))` |
| Variance | Difference between two measures. | `measure("Actual") - measure("Budget")` |
| Growth rate | Period-over-period change. | `pct_change(measure("Revenue"), "month")` |
| Moving window | Rolling average or trailing sum. | `moving_avg(measure("Revenue"), literal(3), "month")` |
| Composite | One score from the KPIs placed under it. | None: the score comes from the child KPIs and their weights. |

You can also write custom expressions directly in the formula editor.

### Targets and direction

Each KPI can have a target value. The target determines the reference point for threshold evaluation.

**Target types:** no target, static value, from a measure, prior period value, or custom expression.

**Direction** controls which way is "good":

| Direction | Meaning | Example KPIs |
|---|---|---|
| Higher is better | A larger value is a better result. | Revenue, satisfaction score, conversion rate. |
| Lower is better | A smaller value is a better result. | Cost per unit, error rate, churn, response time. |
| Closer is better | The best result is exactly at the target; any deviation above or below is worse. | Budget adherence, inventory level, production tolerance. |

Direction affects everything on the scorecard card:

- **Gauge and chart visuals** show the needle or bar at a position that reflects how well the KPI is performing relative to its target, not just the raw ratio. For example, a "lower is better" KPI with a value half its target shows the gauge at 200% (beating the goal by 2x), not at 50%.
- **Variance** is signed so that a positive number always means "beating the goal" and a negative number means "missing the goal", regardless of direction. A cost KPI (lower is better) that is 10 below target shows "+10", not "-10".
- **Trend** reflects whether the KPI is moving in the desired direction. For a "closer is better" KPI, moving from 110 to 105 when the target is 100 is "Improving" (getting closer), even though the raw value decreased. For a "lower is better" KPI, a decrease in value is "Improving".
- **Colour coding** on trend chips and goal-delta badges follows the direction-aware signal: green means the KPI is doing well relative to its goal, red means it is doing poorly.

### Threshold bands

Threshold bands define the KPI's status. Choose a preset or configure two to five bands. Each band has a label, a colour, a range and, if you want one, a status (Good, Warning, or Poor). The status is shared by the web scorecard and BI clients. In the four-band preset, On Track and Exceeding are both Good.

Tessallite reports a band as you configured it. It never works out a status from the colour, the label or the position of a band. If a band has no status, the KPI shows the band's label and colour, and the status value that BI clients read is empty.

For example, a storage temperature KPI can use the bands "Cold", "Normal" and "Warm", each with its own colour and no status. A reading of 21 degrees shows "Normal" in that band's colour. The scorecard counts the KPI under **No status**.

When you set the KPI direction, the default threshold bands adjust automatically:

- **Higher is better**: green at the top of the scale (e.g. 80-100 = On Track), red at the bottom (0-50 = Off Target).
- **Lower is better**: green at the bottom (e.g. 0-50 = On Track), red at the top (80-100 = Off Target). This reflects the fact that low values are good.
- **Closer is better**: green in the middle (e.g. 70-100 = On Track), red at the extremes (0-30 = Off Target). This reflects the fact that the best result is near the target, and deviations in either direction are worse.

You can always customise bands after the defaults are applied.

**Evaluation types:** percentage of target, absolute variance, percentage variance, z-score (statistical), percentile rank (peer group).

A colour-blind-safe palette option is available.

### Trend detection

Tessallite compares the current KPI value against the previous period to detect a trend:

| Trend | Icon | Meaning |
|---|---|---|
| Improving | Green up arrow | Value is moving in the desired direction. |
| Stable | Grey flat arrow | Value is within the trend threshold. |
| Declining | Red down arrow | Value is moving against the desired direction. |

**How direction affects trend:**

- **Higher is better**: an increase is improving, a decrease is declining.
- **Lower is better**: a decrease is improving, an increase is declining.
- **Closer is better**: moving closer to the target is improving, moving further from it is declining. This is measured by comparing the absolute distance from the target (|value - target|), not the raw value direction. Moving from 90 to 95 when the target is 100 is improving (distance shrank from 10 to 5). Moving from 105 to 110 when the target is 100 is declining (distance grew from 5 to 10).

The trend threshold (default 1%) and comparison period (day, week, month, quarter, year) are configurable per KPI.

### Visual types

KPIs can be displayed using different visual presentations:

| Type | Description |
|---|---|
| Traffic light | Three-lamp signal with the active lamp lit green, amber or red by status. |
| Gauge | Circular dial showing performance relative to target. The needle position accounts for the KPI direction, so a "lower is better" KPI that beats its target shows the needle in the green zone. |
| Bullet chart | Horizontal bar that grows to the value over translucent band lanes, with a target marker at the threshold to reach. |
| RAG bar | Solid red/amber/green track with a marker at the value. |
| Progress ring | Circular ring filling toward the target, coloured by status, with the percent shown in the centre. |
| Thermometer | Vertical column rising through the status bands. |

### Persona filtering

When a persona is active, Tessallite checks each SQL statement the KPI would use against that persona's model without executing it. This includes referenced KPIs, composite children, and target expressions. If any statement cannot bind or the check is unavailable, the KPI and its history are withheld. This applies to the scorecard, API, and BI catalogues.

## Composite KPIs

Composite KPIs combine multiple child KPIs using weighted scores. Set a parent KPI and assign weights to each child. The composite value is computed as the weighted sum of child KPI values, with optional normalisation. Until it has a child KPI, a composite has no value: you see it while you build the model, and report users do not.

### How the score is computed

1. Each child is evaluated and **normalised to a 0-100 score** — by default as a percentage of the child's own target (a child at 100 against a target of 200 scores 50).
2. Weights are **renormalised to sum to 1**. Weights of 3 and 1 behave exactly like 0.75 and 0.25, so you can use any convenient scale.
3. Children with **no value or no usable target are excluded**, and the remaining weights are renormalised. If every child is excluded, the composite has no value.
4. The composite's own status, trend, and formatting are then computed from the score against the composite's target — exactly the same way as for any other KPI, and identically wherever the KPI appears (KPIs panel, Scorecard, the `$KPIs` table for BI tools).

### When a child input breaks

There are two very different reasons a child can end up with no value, and the platform now treats them differently:

- **No data.** The child evaluated correctly but simply has nothing to show for the current slice (for example, a region with no sales this month). This is normal. The child is quietly dropped, the remaining weights renormalise, and the parent keeps showing a healthy score. Nothing is flagged.
- **A broken input.** The child's evaluation **failed** — for example its formula references something that no longer exists, the underlying query errored, or it tripped a nesting or circular-reference guard. This is not "no data"; it means one of the numbers feeding your score is broken.

When a child is broken, the composite still computes its score from the children that did work, but it now carries a visible **Degraded** badge on its scorecard card. Hover the badge to see exactly which child failed and why. This stops a broken input from being silently swept under the rug while the parent shows a falsely confident number.

If **every** child is broken, there is nothing trustworthy left to score from, so the composite shows an error instead of inventing a number.

### Nested composites

A composite can itself be the child of another composite. The platform scores these **recursively, from the bottom up**: the inner composite's weighted score becomes its raw value inside the outer composite, and is normalised against the inner composite's own target like any other child. Example: an "Overall Health" composite whose only child is a "Financial Health" composite scoring 40 against a target of 50 evaluates to 80 (40/50 of target, normalised to 0-100).

Two guard rails apply, and both fail with a clear error rather than a silently wrong number:

- **Nesting is limited to 5 composite levels.** Deeper hierarchies return "Composite evaluation failed — composite nesting deeper than 5 levels". If you hit this, your scorecard tree is probably trying to do too much in one number — split it.
- **Circular references are rejected.** Ownership and value/target references are checked together, so a child cannot refer back to its composite parent.

### Who sees what

Composite scores respect the viewer's privileges. A persona can see a composite only when the SQL for every child and target can bind under that persona. Draft children remain subject to draft access rules. A child value or target that reaches a KPI denied by row security is different: the whole composite is marked **Restricted**, and visible siblings are not renormalised into an apparently complete score. A viewer and an admin can see different scores when draft-child access differs; a persona bind refusal hides the composite entirely. When comparing numbers across users, check certification status and persona scope first.

## The KPI Scorecard

The KPI Scorecard provides a live, at-a-glance view of all KPIs in a model.

![The KPI Scorecard for ModelX, open on the KPIs tab. The summary bar reads 6 total KPIs — 3 Good, 1 Warning, 2 Poor — with filters for certification, display folder, indicator type, and a "viewing as persona" preview. Below, the Sales Performance folder shows cards for Avg Transaction Value (bullet chart, $2,504.71, On Track), Gross Margin % (72.5%, On Track), and Net Sales (bullet chart, $141.5M, Near Target), each with its current value, goal, gap-to-goal, and status badge.](../assets/screencaps/kpi-scorecard.png)

Each card is built from one server-computed evaluation, so the visual, the value, the gap-to-goal, and the status badge always tell the same story. The summary bar at the top counts how many KPIs are Good, Warning, or Poor, and the filters let you narrow by certification, folder, or indicator type — or preview the board as a specific persona before you publish.

### What it shows

- **Summary bar** -- total KPI count and chips showing how many are Good, Warning, Poor, or Unknown.
- **Filters** -- narrow the board several ways, in any combination:
  - **Certification** -- All, Certified only, or Deprecated.
  - **Display folder** -- show one folder, or all folders.
  - **Indicator type** -- show only the KPIs with one indicator type: None, Traffic light, Gauge or Scorecard.
- **Viewing as persona** -- preview the board exactly as a chosen persona would see it. KPIs whose value, child, or target cannot bind under that persona drop out of view, so you can confirm what each audience is allowed to see before you publish. Choose "Default (no persona)" to see everything you are allowed to see.
- **KPI cards** -- a responsive grid of cards, each showing the KPI name, certification badge, current formatted value, status colour, trend arrow, and sparkline. On a card with a gauge, the needle, its coloured band, and the status badge always agree — they are plotted from one server-computed position, even for "lower is better" KPIs and percentile or z-score thresholds where the good and bad ends are reversed.
- **Grouping** -- KPIs are grouped by their display folder.

### How evaluation works

The scorecard evaluates KPIs using the `evaluate-batch` endpoint. Each KPI's expression is compiled to SQL and executed via the query-router. Results include the computed value, formatted value, status code, status colour, trend direction, and sparkline data points.

Results are cached with a configurable TTL. The cache is invalidated when a KPI is created, updated, deleted, reverted, or the model is deployed. Composite-child changes also invalidate the parent and KPIs that depend on it.

In XMLA pivots, an ordinary dimension slicer is translated into governed KPI
filters, so value, goal and status are calculated for the same slice. Filtered
requests are not served from the model-wide KPI cache or measure prefetch. If a
calculated set, range union, unknown dimension or other slicer shape has no exact
filter equivalent, Tessallite refuses the request instead of showing an
unsliced certified result.

## Snapshots

KPIs can capture periodic snapshots of their evaluated values for historical tracking. Snapshot frequency and retention are configured per KPI, in the wizard or in the guided builder, for draft and certified KPIs alike. A KPI has no schedule until you choose one.

Available frequencies: hourly, daily (midnight or 6 AM), weekly (Mondays), monthly (1st), quarterly (1st of Jan/Apr/Jul/Oct). Retention ranges from 7 to 365 snapshots.

## Governance

### Certification lifecycle

| Status | Meaning |
|---|---|
| **Draft** (default) | Available for use, not formally endorsed. |
| **Certified** | Reviewed and approved for organisational use. Green badge. |
| **Deprecated** | No longer recommended. Orange badge. Optionally linked to a replacement KPI. |

Certification and deprecation are gated by ownership: only the KPI owner or an admin can change the certification status.

### Version history

Each save creates a new version. Versions can be compared and reverted from the wizard review step.

### Audit trail

All KPI operations (create, update, delete, certify, deprecate, revert) are logged to the audit trail.

## JDBC and XMLA exposure

KPIs are exposed to BI tools via the gateway:

- **XMLA** -- MDSCHEMA_KPIS returns only deployed KPI rows that the model service admits for the connected persona and whose `KPI_VALUE` is an executable native member. The `KPI_VALUE` member is the same member the Execute path resolves; composite parent/child relationships and weights are included when the tree is natively executable without dangling rows.
- **JDBC** -- A virtual `$KPIs` table is registered for each model (e.g. `Sales$KPIs`). BI clients can query it like a regular table:

```sql
SELECT * FROM "Sales$KPIs"
```

The table returns one row per KPI with columns: `kpi_name`, `value`, `target`, `status`, `status_label`, `trend_pct`, `formatted_value`, `evaluated_at`. Values are refreshed automatically by the scheduler snapshot sweep and by on-demand batch evaluations. You can choose columns, filter KPIs, sort them, and limit the rows. The same choices apply when you send this SQL through the REST query API. A query that cannot be supported gives an error. Totals, averages and comparisons on `value`, `target` and `trend_pct` are exact, without rounding. Live evaluations and cached scorecards preserve the same numeric digits; display formatting does not change queried values. `evaluated_at` sorts and compares by the moment it records, whatever its time zone, and you can compare it with `CAST('2026-10-16' AS DATE)` or a `TIMESTAMP` literal. A query that exceeds the scorecard statement work or result limits gives an error. Small self-joins are supported.

When row security or persona filters prevent the stored scorecard from applying to you, or security cannot be checked, the REST query response contains no rows and explains that the scorecard was withheld. `COUNT` and `SUM` are not computed over that unavailable scorecard. JDBC evaluates the scorecard live for your access scope.

For SQL windows over decimal KPI columns, numeric offset `RANGE` frames give an error; use `ROWS` or an unbounded `RANGE` frame. Numeric functions without exact support also give an error.

When a query combines whole numbers with decimal KPI values, matching, sorting,
totals and duplicate removal compare their numeric values exactly. `IN` and
`NOT IN` also keep SQL's rules for NULLs and empty subqueries. If you explicitly
cast a number or evaluation timestamp to text, it sorts and compares as text;
for example, text `10` sorts before text `2`. An explicit floating-point cast
uses approximate SQL arithmetic; other numeric KPI calculations stay exact.

## KPIs in the conversational agent

The conversational agent can evaluate KPIs on demand using the `evaluate_kpi` tool. When a user asks about KPI performance, the agent retrieves the list of non-deprecated KPIs from the model profile and evaluates any of them.

## KPIs in the Excel plugin

The Tessallite Excel Add-in provides KPI access via the Cube Formula Wizard and custom worksheet functions:

- `=TESS.KPIVALUE("kpi_id")` -- returns the current evaluated value.
- `=TESS.KPIGOAL("kpi_id")` -- returns the target value.
- `=TESS.KPISTATUS("kpi_id")` -- returns the status code (1 = Good, 0 = Warning, -1 = Poor).

## Best practices

- **Use safe_div for division.** Always use `safe_div()` instead of `/` to avoid divide-by-zero errors.
- **Name KPIs clearly.** Use display names that business users will recognise.
- **Organise with display folders.** Group related KPIs so the Scorecard is scannable.
- **Certify KPIs before sharing.** Certification signals which KPIs are the official, approved metrics.
- **Deprecate instead of deleting.** Deprecating preserves version history and audit trails.
- **Set up alerts for critical KPIs.** Use threshold breach alerts to get notified early.
- **Assign a time dimension** for time intelligence functions to work correctly.
- **Use composite KPIs** for balanced scorecards that combine multiple metrics.

## Related

- [Alert Configuration](../admin/alert-configuration.md)
- [Define Measures](../modelling/define-measures.md)
- [Agent Chat](../agent/agent-chat.md)
- [Tessallite Excel Add-in](../integrations/excel-add-in.md)

---

<- [Calendar Types](calendar-types.md) | [Home](../index.md) | [Create a Project ->](../modelling/create-a-project.md)
