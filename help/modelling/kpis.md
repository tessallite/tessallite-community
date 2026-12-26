---
title: "KPIs"
audience: modeller
area: modelling
updated: 2026-12-17
---

## What this covers

How to create, manage, and certify KPIs inside Model Builder. Tessallite provides two creation paths:

1. **Business Builder** -- a guided form where you pick measures, time windows, and filters from dropdowns. No expression language required. Best for business users.
2. **Advanced KPI Wizard** -- a 5-step wizard with full control over expressions, thresholds, governance, and formula editor. Best for modellers and power users.

For a full conceptual overview including the expression language reference, scorecard, alerts, and integrations, see [KPIs (concept)](../concepts/kpis.md).

---

## Working persona and fact group

KPI previews, the deployed scorecard and field choices use the current [working selection](model-canvas-tour.md#working-persona-and-fact-group). Changing that selection clears the prior preview's authority; a delayed response cannot enable Save or replace the current value. Excluded fields and KPI actions remain disabled with a reason.

Supported saves and historical version restores are qualified by the existing KPI compiler/binding owner over the full definition before mutation. Inner and outer aggregation choices of a two-level KPI travel together; they are not recomputed in the client. Refused definitions or stale dialogs cannot write.

A shared historical KPI artifact is not relabelled as a newly scoped result. If a particular stored-artifact operation cannot prove the current requested context, it refuses; use a supported current evaluation instead.

---

## Before you start

- You must have a model open in Model Builder with at least one measure defined.
- If you plan to use time intelligence functions (`prior_period`, `moving_avg`, etc.), assign a time dimension to the KPI.
- If you plan to use KPI hierarchies (composite KPIs), create child KPIs before assigning a parent.

---

## Creating a KPI (Business Builder)

The Business Builder is the default creation path. Click **Add KPI** in the KPIs panel to open it.

### Name

Enter a descriptive name for your KPI. This is the label that appears in dashboards, scorecards, and BI tool queries. Choose a name that a business user would recognise, such as "Monthly Revenue Growth" or "Customer Retention Rate".

### Formula type

The formula picker organises the eleven formula types into three categories. Toggle between the categories using the segmented bar at the top, then click a formula card to select it. Each card shows a short description and an icon -- click the one that matches what you want to measure.

After selecting a formula card, the builder shows the relevant controls for that type. The sections below walk through each type with a realistic business scenario, step-by-step instructions, and guidance on when to use it.

---

#### Single measure

**What it does:** Aggregates one measure from your model using a function you choose (sum, average, min, max, count, or count distinct).

**When to use it:** You want to track one number over time -- total revenue, average order value, maximum delivery days, or the count of invoices in a period. This is the most common formula type and the right starting point for most KPIs.

**Scenario:** Your operations team wants to track the average number of days between order placement and delivery, measured monthly.

**How to build it:**

1. Open the KPI Business Builder (click **Add KPI** in the KPIs panel).
2. Give it a name: "Average Delivery Days".
3. In the formula picker, select the **Measure** category, then click the **Single measure** card.
4. From the **Measure** dropdown, select "days_to_deliver" (or whatever your delivery-time measure is called).
5. From the **Aggregation** dropdown, select **Average**. The other options are Sum (total), Min (fastest), Max (slowest), Count (how many rows), and Count Distinct (how many unique values).
6. In the **Time window** section, pick "Invoice Date" as the time dimension and "Last complete month" as the preset. This ensures you always see a full month of data, not a partial one.
7. Click **Preview** to see the current value.
8. Set direction to **Lower is better** (fewer delivery days = better).
9. Set a static target (e.g. 5 days) and configure threshold bands.
10. Click **Save**.

**Tip:** If you pick "Count Distinct" as the aggregation, the system counts unique values of the measure column. For counting unique values of a dimension (like unique customers), use the **Count distinct** formula type instead.

---

#### Count records

**What it does:** Counts the total number of rows (records) that match your time window and filters. No measure selection needed -- it counts rows, not values.

**When to use it:** You want to know "how many" without caring about a specific numeric column. Examples: total orders this month, number of support tickets, number of transactions, number of deliveries.

**Scenario:** The finance team wants a KPI showing the total number of invoices issued last month.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Monthly Invoice Count".
3. Select the **Measure** category, then click the **Count records** card. No further formula controls appear -- the system counts all rows.
4. In **Time window**, select "Invoice Date" and preset "Last complete month".
5. Optionally add a **Filter** to exclude cancelled invoices: click Add filter, select "Invoice Status", operator "not equals", value "Cancelled".
6. Click **Preview** to see the count.
7. Direction: **Higher is better** (more invoices = more business).
8. Save.

**Tip:** Count records counts ALL rows. If you have one row per invoice line item (not per invoice), the count will be line items, not invoices. In that case, use **Count distinct** on the invoice ID dimension instead.

---

#### Count distinct

**What it does:** Counts the number of unique (distinct) values of a chosen dimension. Unlike count records which counts rows, this counts unique identifiers.

**When to use it:** You want to know "how many different things" -- distinct customers who ordered, distinct products sold, distinct regions with activity.

**Scenario:** The sales team wants to track how many unique customers placed at least one order last quarter.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Active Customers (Quarterly)".
3. Select the **Measure** category, click the **Count distinct** card.
4. From the **Dimension** dropdown, select "Customer ID" (or "Customer Name" -- whichever represents one customer per value).
5. In **Time window**, select "Order Date" and preset "Last complete quarter".
6. Click **Preview**.
7. Direction: **Higher is better**.
8. Save.

**Tip:** Choose the dimension carefully. Counting distinct "Customer Name" works if names are unique. If two customers share a name, count distinct "Customer ID" instead.

---

#### Ratio

**What it does:** Divides one measure (numerator) by another measure (denominator). The system uses safe division internally, so you never get a divide-by-zero error -- it returns null instead.

**When to use it:** You want a rate, efficiency metric, or unit economics figure. Examples: revenue per employee, cost per unit, selling price divided by cost, defect rate (defects / total items).

**Scenario:** The procurement team wants to track the markup ratio: selling price divided by cost.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Selling Price to Cost Ratio".
3. Select the **Compare** category, click the **Ratio** card.
4. In the **Numerator** dropdown, select "Selling Price".
5. In the **Denominator** dropdown, select "Cost Total".
6. In **Time window**, select "Last complete month".
7. Click **Preview**. You should see a number like 1.45 (meaning selling price is 1.45x the cost).
8. Direction: **Higher is better**.
9. Set format to decimal (2 places) or use a unit label like "x".
10. Save.

**Important:** The time window and filters apply to both numerator and denominator equally. If you filter to "Country = Germany", both measures are calculated for Germany only.

**Tip:** For percentage ratios (like conversion rate), multiply by 100 in your mind or set the format token to percentage. The raw ratio 0.12 means 12%.

---

#### Compare periods

**What it does:** Compares the current period value to a prior period. Produces a variance (difference), percentage change, or both.

**When to use it:** You want to answer "how is this period compared to the previous one?" -- month-over-month revenue change, quarter-over-quarter growth, year-over-year comparison.

**Scenario:** The executive team wants a KPI showing this month's revenue compared to last month.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Revenue MoM Change".
3. Select the **Compare** category, click the **Compare periods** card.
4. Select the **Measure**: "Revenue".
5. Select the **Comparison type**: "Prior period" (or "Same period last year" for YoY).
6. Select the **Period grain**: "Month".
7. In **Time window**, select "This month" (the system automatically calculates last month for comparison).
8. Click **Preview**. You see the current value, the comparison value, and the variance.
9. Direction: **Higher is better**.
10. Save.

**Tip:** "Last complete month" is safer than "This month" if you want full-period comparisons without partial data.

---

#### Compare measures

**What it does:** Compares two different measures to produce a variance (absolute or percentage). Unlike ratio which divides, this subtracts or calculates percentage variance.

**When to use it:** You want to track the gap between two related numbers -- actual vs budget, revenue vs cost, forecast vs actual.

**Scenario:** Finance wants to track the absolute variance between actual revenue and budgeted revenue.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Revenue vs Budget Variance".
3. Select the **Compare** category, click the **Compare measures** card.
4. Select the **Primary measure**: "Actual Revenue".
5. Select the **Comparison measure**: "Budget Revenue".
6. Select the **Variance type**: "Absolute" (or "Percentage" for a % gap).
7. In **Time window**, select "Last complete month".
8. Click **Preview**. Positive means actual exceeded budget.
9. Direction: **Higher is better** (over-budget is good for revenue).
10. Save.

---

#### Target comparison

**What it does:** Compares a measure's current value against its target. Shows attainment percentage, absolute variance from target, or percentage variance from target.

**When to use it:** You have a specific goal number (set as the KPI target) and want the KPI to show how close you are.

**Scenario:** Sales has a quarterly target of 500,000 and wants to see attainment percentage.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Quarterly Revenue Attainment".
3. Select the **Compare** category, click the **Target comparison** card.
4. Select the **Measure**: "Revenue".
5. Select the **Comparison mode**: "Attainment %" (value / target * 100).
6. In **Time window**, select "This quarter".
7. Set **Target type** to "Static value" and enter 500000.
8. Click **Preview**. You see something like 78% (meaning 78% of target reached so far).
9. Direction: **Higher is better**.
10. Save.

**Tip:** You can also set the target from a measure (e.g. a "Planned Revenue" column in your data) instead of typing a static number.

A measure target can appear under **Target expression** when you reopen the KPI. Saving preserves the comparison against that measure.

---

#### Moving average

**What it does:** Calculates the rolling average of a measure over a specified number of periods. Smooths out short-term fluctuations to reveal trends.

**When to use it:** You want a smoothed trend line rather than jumpy period-to-period values. Common in manufacturing (defect rate smoothing), finance (rolling returns), and operations (moving average of processing time).

**Scenario:** Quality control wants a 3-month moving average of the return rate (returned units as a share of units received) to detect gradual quality drift.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Return Rate (3-Month Moving Avg)".
3. Select the **Analyze** category, click the **Moving average** card.
4. Select the **Measure**: "Return rate" (`return_rate`: quantity received on returned invoice lines divided by quantity received, totalled for each month).
5. Set the **Window size** to 3.
6. Set the **Grain** to "Month" (each period in the average is one month).
7. In **Time window**, select "Last 12 months" (so there is enough history to calculate the 3-month window).
8. Click **Preview**.
9. Direction: **Lower is better** (fewer returns = better).
10. Save.

**Pitfall: Averaging a percentage.** If the measure is already a percentage (like return rate), the moving average simply averages those percentages. This is mathematically correct only if each period has roughly the same volume. If January had 100 items and February had 10,000 items, a simple average of their return rates gives January's rate equal weight to February's -- which may not be what you want. In that case, consider creating a ratio KPI (total returned / total received) with a trailing-sum time calculation on both numerator and denominator.

---

#### Exception / SLA

**What it does:** Measures how well a threshold or service-level agreement is being met. Three sub-types: compliance percentage (% of records meeting the rule), breach count (how many records violate it), or backlog (count of currently open items past the threshold).

**When to use it:** You have a business rule with a numeric boundary -- "deliveries must arrive within 5 days", "response time must be under 2 hours", "invoices must be paid within 30 days" -- and want to measure how often that rule is met or broken.

**Scenario:** Logistics has an SLA that 95% of orders must be delivered within 5 days.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Delivery SLA Compliance".
3. Select the **Analyze** category, click the **Exception / SLA** card.
4. Select the **SLA type**: "Compliance %" (alternatively "Breach count" or "Backlog").
5. Select the **Measure** to evaluate: "Days to Deliver".
6. Set the **Comparator**: "less than or equal".
7. Set the **Threshold value**: 5.
8. In **Time window**, select "Last complete month".
9. Click **Preview**. You see a percentage like 92.3% (meaning 92.3% of deliveries met the 5-day rule).
10. Direction: **Higher is better** (for compliance %; for breach count use Lower is better).
11. Set a static target of 95 (the SLA target) and configure threshold bands.
12. Save.

**Tip:** Use "Breach count" when you want to know the absolute number of violations (e.g. 47 late deliveries). Use "Backlog" when you are tracking currently-open items that have already exceeded the threshold (e.g. 12 invoices overdue past 30 days right now).

---

#### Share and rank

**What it does:** Calculates a measure's share of the total, or ranks dimension members by a measure. Sub-types: share of total (percentage), rank (ordinal position), or top N contribution (what fraction the top N members contribute).

**When to use it:** You want to understand relative contribution or position -- market share by region, rank of a product by revenue, or what percentage of sales come from the top 5 customers.

**Scenario:** Marketing wants to know what percentage of total revenue comes from the "Enterprise" customer segment.

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Enterprise Revenue Share".
3. Select the **Analyze** category, click the **Share and rank** card.
4. Select the **Share type**: "Share of total" (or "Rank" or "Top N contribution").
5. Select the **Measure**: "Revenue".
6. Select the **Dimension** to partition by: "Customer Segment".
7. In **Filters**, add: Customer Segment equals "Enterprise".
8. In **Time window**, select "Last complete quarter".
9. Click **Preview**. You see something like 42% (Enterprise contributes 42% of total revenue).
10. Direction: **Higher is better**.
11. Save.

**Tip:** "Top N contribution" answers "how concentrated is our revenue?" If the top 3 customers contribute 80% of revenue, that is a concentration risk worth monitoring.

---

#### Composite score

**What it does:** Combines multiple measures into a single weighted score. Each input measure gets a weight (summing to 1.0 or 100%), and the result is the weighted combination.

**When to use it:** You want a single health index that blends several dimensions -- customer satisfaction score (combining NPS + retention + response time), supplier quality index, or operational health combining several metrics.

**Scenario:** Operations wants a single "Supplier Health Score" combining on-time delivery (weight 40%), defect rate (weight 30%), and cost competitiveness (weight 30%).

**How to build it:**

1. Open the KPI Business Builder.
2. Name: "Supplier Health Score".
3. Select the **Analyze** category, click the **Composite score** card.
4. Add components:
   - Measure: "On Time Delivery Pct", Weight: 0.4
   - Measure: "Quality Score", Weight: 0.3
   - Measure: "Cost Competitiveness Score", Weight: 0.3
5. The system calculates: (On Time * 0.4) + (Quality * 0.3) + (Cost * 0.3).
6. In **Time window**, select "Last complete month".
7. Click **Preview**.
8. Direction: **Higher is better**.
9. Save.

**Important:** Composite scores work best when all input measures are on comparable scales (e.g. all are 0-100 percentages). If one measure is in dollars and another is a count, the weighted sum is meaningless. Normalise the inputs first (create each as a separate KPI on a 0-100 scale) and then combine.

**Nesting composites:** A composite KPI can itself be a child of another composite — its weighted score feeds the parent, normalised against its own target like any other child. Nesting is limited to 5 composite levels and circular references are rejected; both cases produce a clear error instead of a wrong number. See [KPI concepts](../concepts/kpis.md) for the full scoring rules, including how weights renormalise and why viewers with different privileges can see different composite scores.

**Broken inputs are flagged:** If one of a composite's child KPIs fails to evaluate (a broken formula, a query error), the composite still scores from its working children but shows a **Degraded** badge on its scorecard card naming the broken child. A child that simply has no data is dropped quietly. See [KPI concepts](../concepts/kpis.md) for the difference between a broken input and no data.

### When a KPI shows "Restricted" instead of a number

Sometimes a KPI card shows no number and a small **Restricted** badge. This is not a broken KPI and it is not missing data. It means the model has row security switched on, and the rules do not give your role permission to see any rows at all — so there is nothing for the KPI to add up.

Three different situations can all leave a KPI card blank, and the card tells you which one you are looking at:

| What you see | What it means | What to do |
| --- | --- | --- |
| A **Restricted** badge and no number | Row security on this model gives your role access to no rows | Ask an administrator to give you a role or persona that covers the data you need |
| No badge and no number | The query ran fine, but there genuinely are no matching rows | Widen the time window or remove a filter |
| An error message on the card | The formula or the model itself has a problem | Fix the formula, or check that the measures it uses still exist |

Hover over the **Restricted** badge for the full explanation.

**Worth knowing if you build models:** the moment a model gets its first row-security rule, everybody whose role is not named in a rule sees nothing — including you, and including administrators. That is deliberate: it is safer to show nothing than to accidentally show data a rule was meant to hide. If you add a rule and the whole model suddenly goes blank for you, that is why. Add a rule that covers your own role, or set up a persona that is allowed to see everything, and the numbers come back. See [Configure row security](configure-row-security.md).

### When a KPI needs a time dimension

Some KPI settings only make sense against a date. If you use any of these, the
KPI must have a **time dimension** chosen:

- a **time calculation** (year to date, versus last month, 3-month average, and
  so on);
- a **balance-style reduction** — telling the KPI to take the closing, opening,
  average, highest or lowest value per day, week, month, quarter or year
  instead of adding every row up;
- **carry forward**, which fills a gap with the last known value;
- an **aggregate of aggregate** whose inner grain is a period (for example
  "average of the monthly totals").

If a KPI asks for one of these but no time dimension is set, the card shows an
error instead of a number. That is deliberate. There is no safe guess: picking
some other date column would quietly answer a different question, and the
number would look perfectly ordinary while being wrong. Choose the date that
represents when the business event happened, and the KPI calculates.

### Choosing the reduction grain

When you tell a KPI to take a closing or average value rather than a total, you
also choose the period it resets on. The grain must be one of:

`day`, `week`, `month`, `quarter`, `year`

These are the only accepted values. A typo such as "monthly", or the name of a
column, is rejected when you save. Older KPIs that somehow carry a different
value show an error rather than a number.

The reason is worth understanding. "Closing balance per month" means: group the
rows into months, and take the last value in each. If the grouping is by
something that is not a period — a column such as `account_code`, say — the KPI
no longer has a "last value per month" to return, so it hands back one row it
happened to pick. That number looks like a balance and is not one.

### Balances combined with time calculations

You can combine the two: "the trailing three months of the closing balance",
"year to date on the closing balance", "last month's closing balance".

Tessallite reduces each period FIRST and then does the time arithmetic. With
daily balances of 100, 120 and 90 in March, March contributes 90 — the closing
balance — not 310, the sum of the three days. A trailing three-month sum adds
the three monthly closing balances together.

**Carry forward on a time calculation.** If you also switch carry forward on,
it is applied inside each period as that period is worked out. Say March has a
balance on the 1st and the 3rd but nothing on the 2nd: the 2nd takes the 1st's
value, and March's average is worked out over all three days instead of two.

Two things are worth knowing about where the filling stops:

- It fills **inside** a period, never across one. February's last balance does
  not carry into March, because each period is worked out on its own. So if a
  period starts with a gap — no balance yet on its first day — that first day
  stays empty; there is nothing earlier in that period to copy.
- It fills days that exist but have **no value**. It does not invent days, or
  months, that have no rows at all. A period with nothing in it stays empty.

While you are still building a balance-style KPI, the preview's trend line (the
sparkline) shows the KPI's own value for each period: for a closing balance, each
point is that period's closing balance. One exception: a KPI that uses carry
forward has no preview trend line, because carrying a value into a period from the
one before cannot be shown one period at a time. Once the KPI is saved, its trend
chart is built from real saved readings.

### Time calculation (optional)

Most formula types offer a "+ Add time calculation" link below the formula controls. Clicking it adds a secondary time-variant calculation that transforms the base formula's result over time. This is different from the time window -- the time window says "look at data from last month", while the time calculation says "compare this month to last month" or "average across the last 3 months".

**When to use it:** You already have a base formula (like Sum of Revenue) and you want the KPI to automatically do something comparative or rolling with it. Without a time calculation, the KPI just shows the raw value for the chosen time window. With a time calculation, it can show change, trend, or smoothed values.

**How the two layers work together:**

- Base formula: Sum of Revenue
- Time window: Last 12 months
- Time calculation: YoY growth %

Result: The system calculates this month's revenue and compares it to the same month one year ago, showing the percentage change. The "Last 12 months" time window ensures there is enough historical data for the year-ago comparison to work.

**Available calculations and when to use each:**

**Current** -- No transformation. The KPI shows the raw value from the base formula for the chosen time window. Use this (or leave the time calculation empty) when you just want a straight number.

**Prior period** -- Shows the value from the previous period (previous month, previous quarter, etc., depending on the grain you select). Use this when you want the KPI to answer "what was the number last period?" -- useful as a reference point alongside a current-value KPI, or for building dashboards that show "current vs previous" side by side.

**Period to date** -- Running total from the start of the current period. For example, "Quarter to date revenue" sums all revenue from the start of this quarter through today. Use this when you want to track cumulative progress toward a periodic goal. The grain control determines what "period" means: select "Quarter" for QTD, "Year" for YTD, "Month" for MTD.

**Trailing sum** -- Rolling sum over the last N periods. For example, "trailing 12-month revenue" sums the last 12 complete months. Use this when you want a rolling total that smooths out seasonal patterns. Set the **number of periods** (e.g. 12) and the **grain** (e.g. Month). The result is always a sum, not an average.

**Moving average** -- Rolling average over the last N periods. For example, "3-month moving average of defect rate" averages the last 3 months. Use this to smooth noisy metrics and reveal underlying trends. Set the **number of periods** and **grain**. This is mathematically equivalent to trailing sum divided by N.

**Lag** -- Value from exactly N periods ago. "Lag 1 month" shows last month's value. "Lag 3 quarters" shows the value from 3 quarters back. Use this when you need a historical reference point at a fixed offset -- for example, showing "what was our headcount 6 months ago" alongside the current headcount.

**Lead** -- Value from N periods in the future. Only meaningful if your data includes forecasts or future-dated records. Rarely used in actuals-based KPIs.

**Percentage change** -- The percentage difference between the current period and the prior period: `(current - prior) / prior * 100`. Use this for month-over-month or quarter-over-quarter growth rates without needing to build a ratio formula. A positive number means growth; a negative number means decline.

**YoY value** -- The value from exactly one year ago (same period, prior year). Use this when seasonality makes month-over-month comparisons misleading -- comparing December to December is more meaningful than comparing December to November in retail, for example.

**YoY growth %** -- The year-over-year percentage change: `(this year - last year) / last year * 100`. This is the most common growth KPI in business reporting. Use it whenever you need to show annual growth while accounting for seasonality.

**CAGR** -- Compound Annual Growth Rate. Calculates the smoothed annual growth rate over multiple years, assuming constant compounding. Use this for long-horizon metrics where you want to communicate "we grew at X% per year on average over the last 5 years". Requires multiple years of data.

**Practical guidance:**

- If you just want "this month's number", leave time calculation empty or set it to Current.
- If you want "how much did it change from last month", use Percentage change.
- If you want "how does this month compare to the same month last year", use YoY growth %.
- If you want a smoothed trend line, use Moving average.
- If you want a running total, use Trailing sum or Period to date.
- If your metric is noisy (varies wildly month to month), moving average is your friend.
- If your business is seasonal (retail, travel, agriculture), YoY comparisons are more honest than month-over-month.

### How a KPI counts its periods

A KPI answers "how are we doing now", so its periods are counted from today's date: "this month" is the calendar month that contains today, "month to date" runs from the first day of that month through today, and "prior period" is the same interval one month, quarter or year earlier. On 8 October, revenue month to date is 1 to 8 October and its prior period is 1 to 8 September.

This is different from a time-comparison measure on a report (year to date, prior year and the others; see [Configure Time Variants](configure-time-variants.md)). Those take their periods from the time hierarchy on the report, so the same measure follows a fiscal or a retail calendar when that hierarchy is on the report.

A guided KPI uses the same date field and calendar for its time window, calculation and preview trend periods. Standalone time calculations and period reductions, such as a monthly closing balance, also use the calendar declared for their date field. If Tessallite cannot use that calendar to calculate the value or its target, the KPI reports the calendar problem and withholds the result. Use a time-comparison measure on the report for a table-defined calendar the KPI calculation cannot use.

In Model Builder, mark the dimension as a time dimension to make it available in the guided KPI's date field picker.

On a supported fiscal calendar, year and quarter windows use the configured fiscal start month. Fiscal period-to-date uses that start month as well. A date field with no declared calendar uses the model's fiscal year start from the deployed model, so editing the fiscal year start in the draft changes KPI values only after you deploy.

### Time window

The time window defines which data is included in the KPI calculation. It answers the question: "calculate this number using data from when to when?"

The governed query router reads the reference date and time from the source. Tessallite reuses that reading for the value, target and period calculations, including custom date filters. The source connection's configured time zone, or its database default, decides what "today" means.

Moving averages and trailing sums use calendar periods. With no explicit end, the current whole period counts toward the selected n periods. An explicit end selects the ending period and caps its rows; the start limits which rows may contribute. Empty periods do not pull older data into the window. To limit the current period to today, choose an explicit to-date range.

Every KPI should have a time window unless it is measuring an all-time cumulative value. Without a time window, the KPI evaluates against ALL data in the model -- which is rarely what you want for an operational metric.

**Choosing a time dimension:** If your model has multiple date columns (Order Date, Invoice Date, Ship Date, Payment Date), you must pick one. Choose the date that best represents "when did this business event happen" for the question you are answering:

- Tracking delivery performance? Use Ship Date or Delivery Date.
- Tracking revenue? Use Invoice Date (when the revenue was recognised).
- Tracking customer activity? Use Order Date (when the customer acted).

**Available presets:**

**Relative presets** lock to calendar boundaries:

- **Today** -- just today's data. Useful for real-time operational dashboards.
- **This week / month / quarter / year** -- the whole current period, including later-dated rows within it. Use a custom range ending today for a to-date total. A period-to-date calculation always stops at today, even when its time window ends later.
- **Last week / month / quarter / year** -- the entire previous calendar period. Useful for review meetings where you discuss completed periods.
- **Last complete week / month / quarter / year** -- same as "last", but explicitly avoids any partial current-period data. Use this when you want guaranteed apples-to-apples comparisons between periods.

**Rolling presets** count backward from today regardless of calendar boundaries:

- **Last 7 / 14 / 30 / 60 / 90 days** -- a sliding window of exactly that many calendar days. With **Include incomplete period** selected, today counts as one of those days. Otherwise the window ends yesterday.
- **Last 3 / 6 / 12 months** -- a sliding window of complete months. "Last 12 months" always includes 12 full months ending with the most recent complete month.

**Custom range** -- specify exact start and end dates. Use this for one-off analysis or KPIs tied to a fixed campaign period (e.g. "Black Friday 2025 to Cyber Monday 2025"). The start and the end can also be date expressions, for a window no preset covers; see [Date expressions in a time window or a filter](#date-expressions-in-a-time-window-or-a-filter).

When a time calculation shifts a custom range, the shifted end date still includes the whole day. For example, shifting a range ending March 30 one month back in a non-leap year includes all of February 28.

**The "Include incomplete period" checkbox:**

This controls whether the current (still-in-progress) period is included. Example: today is June 15. "Last complete month" gives you all of May. If you tick "Include incomplete period", you also get June 1-15. This matters because partial months always look lower than complete months -- if your KPI shows "revenue last month" and includes a half-month, the number drops every time a new month starts. Generally, leave this unticked for reporting KPIs and tick it for real-time monitoring KPIs.

**Best practices:**

- For executive review KPIs (monthly board packs, quarterly reviews): use "Last complete month/quarter". The number is final and will not change tomorrow.
- For operational dashboards (daily standups, real-time monitoring): use "Last 7 days" or "Last 30 days" rolling windows. These update every day and always show fresh data.
- For growth KPIs with time calculations (YoY, MoM): use a window wide enough to include the comparison period. If you are calculating YoY growth for this month, the window needs to include the same month from last year. "Last 12 months" or "Last 13 months" works well.
- For SLA KPIs: use "Last complete month" so you measure compliance for a finished period.

### Filters

Filters restrict the KPI to a specific business slice. Without filters, the KPI calculates across ALL data in the model (within the time window). With filters, it only includes rows that match your conditions.

**When to use filters:** Whenever your KPI is scoped to a specific segment, region, product line, status, or any other dimension value. Examples: "Revenue for Germany only", "Delivery days excluding cancelled orders", "Customer count for Enterprise segment".

**How to add a filter:**

1. Click **Add filter** in the filter bar.
2. A dimension picker appears. Select the dimension you want to filter on (e.g. "Country", "Customer Segment", "Order Status").
3. Choose an operator and enter the value(s). For equals, in and not in, the value list shows the first 50 values you are allowed to see. When a dimension has more, type part of a value to search all of them, whatever the value type; you can also type a value directly.
4. The filter appears as a chip below the bar showing a readable summary like "Country = Germany".
5. Click the chip to edit it. Click the X on the chip to remove it.
6. Add multiple filters -- they combine with AND logic (all conditions must be true).

**Available operators:**

| Operator | What it does | Example |
|---|---|---|
| **Equals** | Exact match, one value | Country = Germany |
| **Not equals** | Exclude one value | Status not equals Cancelled |
| **In** | Match any of several values | Region in (EMEA, APAC, Americas) |
| **Not in** | Exclude several values | Product not in (Discontinued, Sample) |
| **Greater than** | Numeric comparison | Order Value > 1000 |
| **Greater than or equal** | Inclusive numeric | Days to Deliver >= 5 |
| **Less than** | Numeric comparison | Quantity < 100 |
| **Less than or equal** | Inclusive numeric | Response Time <= 2 |
| **Between** | Inclusive range | Age between 18 and 65 |
| **Like** | Pattern match (% wildcard) | Product Name like %Premium% |
| **Not like** | Exclude pattern | Category not like %Test% |
| **Is null** | Missing values only | Ship Date is null (not yet shipped) |
| **Is not null** | Has a value | Email is not null (has contact info) |

**Autocomplete for categorical values:** When you select "Equals", "In", or "Not in" on a categorical dimension (like Country or Product Family), the value picker queries the actual data and shows an autocomplete dropdown. Start typing and matching values appear. This prevents typos -- you always select real values from your data.

**Date dimension filters:** When you filter on a date dimension, the editor shows date input fields instead of text fields. You can enter specific dates or use relative expressions.

### Date expressions in a time window or a filter

**What it is.** A preset covers the usual windows. When none fits, a custom range and a filter value can be a *date expression*: a value Tessallite works out from the date and time at which the KPI is evaluated. "From the start of the previous quarter to yesterday" and "orders of the current year" are date expressions; so is "the last 45 days".

**Why KPIs have this and measures do not.** A KPI answers "how are we doing now", so "now" is part of its definition. Measures, time comparisons and user-defined attributes must give the same result for the same inputs. Tessallite therefore refuses functions that depend on the time of the query in those definitions.

**Where to write one.**

- Time window: choose **Custom range**, tick **Use date expressions**, and write the start and the end. A plain date (`2026-01-01`) is still accepted at either end.
- Filter: choose the operator (equals, not equals, greater or less than, between, in, not in), set **Filter mode** to **Date expression**, and write the value. The field can be a date or any other field: a year number compared with `EXTRACT(YEAR FROM CURRENT_DATE)` is a valid filter.

**What you can write.**

| You can write | What it gives |
|---|---|
| `CURRENT_DATE`, `'today'` | Today's date |
| `'tomorrow'`, `'yesterday'` | The day after and the day before today |
| `CURRENT_TIMESTAMP`, `now()`, `transaction_timestamp()`, `'now'` | The date and time captured for this KPI evaluation |
| `LOCALTIMESTAMP` | The same, without a time zone |
| `CURRENT_TIME`, `LOCALTIME` | The time of day the query started, with and without a time zone |
| `statement_timestamp()`, `clock_timestamp()`, `timeofday()` | The clock of a PostgreSQL source. `clock_timestamp()` and `timeofday()` move while a query runs, so prefer `CURRENT_TIMESTAMP`. `timeofday()` gives text: write `CAST(timeofday() AS TIMESTAMP)`. Another kind of source has no such function and refuses the query |
| `DATE_TRUNC('unit', date)` | The start of the year, quarter, month, week or day a date falls in |
| `EXTRACT(part FROM date)`, `date_part('part', date)` | One part of a date as a number: year, quarter, month, week, day |
| `age(date, date)`, `age(date)` | The time between two dates, or between a date and today, as an interval (PostgreSQL sources) |
| `CAST(value AS type)`, a date written `'YYYY-MM-DD'`, numbers, `INTERVAL '30 days'`, `+ - * /` | To build the value |

A date expression is a value only. It cannot name a field of the model, contain a query or call any other function; such an expression is refused when you save, with the reason. Pick the field as the time dimension or as the filter's dimension, and write only what it is compared with.

**Worked examples.**

| Need | Setting |
|---|---|
| Previous quarter start through yesterday | Custom range, start `DATE_TRUNC('quarter', CURRENT_DATE) - INTERVAL '3 months'`, end `'yesterday'` |
| The last 45 days | Custom range, start `CURRENT_DATE - INTERVAL '45 days'`, end `CURRENT_DATE` |
| This year so far, on a model whose year is a number field | Filter *Order year* equals, date expression `EXTRACT(YEAR FROM CURRENT_DATE)` |
| Orders due before now | Filter *Due at* less than, date expression `CURRENT_TIMESTAMP` |

**How it is evaluated.** The expression becomes part of the KPI's filter on the model, so your access rules apply as for any KPI. It is written in PostgreSQL form and translated for the model's source; `'today'`, `now()` and the other alternative spellings are replaced by their standard form (`CURRENT_DATE`, `CURRENT_TIMESTAMP`) before translation. Spark does not support the time-only expressions `CURRENT_TIME` and `LOCALTIME`; use `CURRENT_TIMESTAMP` if your filter needs a timestamp. A date-only end includes the whole end day. A timestamp end includes values through the exact time it specifies.

**Pitfalls.**

- A window that ends at `CURRENT_DATE` includes today, which is not finished. End at `'yesterday'` for a number that does not change during the day.
- With a time calculation (prior period, year over year), the window is moved back as a whole. A window from the start of the month to today is compared with the same days one period earlier.
- `clock_timestamp()` is read for every row. Use `CURRENT_TIMESTAMP` unless you have a reason not to.

---

### Using named lists in KPI filters

A **named list** is a saved, reusable set of dimension members. Instead of typing "Germany, France, Italy, Spain, Portugal" into every KPI that needs a "Western Europe" filter, you create a named list once and reference it everywhere.

**What is a named list?**

A named list is a pre-defined set of values for a dimension. It can be:

- **Static** -- a fixed list of values (e.g. "Enterprise Customers" = [Acme Corp, BigCo, MegaInc]).
- **Dynamic (Top/Bottom N)** -- ranks members by a measure when you **Refresh** the list (e.g. "Top 20 Products by Revenue"). Queries recompute the membership within the current caller's governed scope.
- **Query-based** -- the members are determined by a query saved when you **Refresh** the list; queries evaluate it within the caller's governed scope.

Named lists are created and managed separately (see the Named Lists help page). Once created, they can be used in any KPI filter, any pivot query, or any dashboard slicer.

**Why use named lists instead of typing values directly?**

1. **Consistency across KPIs.** If you have 15 KPIs filtered to "Strategic Accounts", changing the list in one place updates all 15 KPIs. Without named lists, you would edit each KPI individually.
2. **Dynamic membership.** Refresh and Deploy save the list definition and a preview of its members. At query time, the membership is recomputed under the caller's current persona and data policies, so a Top 10 can differ between personas. A Named *Query* can be scheduled; a named *list* is refreshed on demand.
3. **Governance.** Named lists can be certified, documented, and version-controlled. Everyone in the organisation uses the same definition of "Western Europe" or "Premium Products".
4. **Complex logic without complexity.** A named list can encode complex membership rules (top N, conditional logic, exclusions) that would be impossible to express in a simple filter.

**How to use a named list in a KPI filter:**

1. In the KPI Business Builder, click **Add filter**.
2. Select the dimension (e.g. "Customer Name").
3. Set the operator to **In** (or **Not in** to exclude list members).
4. In the value picker, switch to **Named List** mode (toggle or tab at the top of the picker).
5. Select your named list from the dropdown (e.g. "Strategic Accounts").
6. The filter chip shows: "Customer Name in [Strategic Accounts]".
7. At evaluation time, the system resolves the named list to its current members and applies them as a WHERE IN clause.

**Example scenario:** The CFO wants separate KPIs for "Top 20 Accounts" and "Long Tail Accounts". Instead of maintaining two lists of customer names:

1. Create a named list "Top 20 Accounts" with type "Top N", dimension "Customer Name", measure "Revenue", N = 20.
2. KPI "Top 20 Revenue" uses filter: Customer Name **in** [Top 20 Accounts].
3. KPI "Long Tail Revenue" uses filter: Customer Name **not in** [Top 20 Accounts].
4. Every month, the list re-resolves. If a new customer enters the top 20, both KPIs update automatically.

**Pitfall:** If you use a static named list and your data changes (a customer name gets corrected, a product is renamed), the named list keeps the OLD value until someone updates it. Dynamic lists (Top N) do not have this problem because they re-resolve from fresh data.

---

### Using parameters in KPI filters

A **parameter** is a placeholder value that can be supplied at runtime. Instead of hard-coding "Country = Germany" into the KPI, you create a parameter called `$Region` with a default value of "Germany". When the KPI is evaluated, the caller can override the parameter to "France" or "APAC" without changing the KPI definition.

**What is a parameter?**

A parameter is a named variable with:
- A **name** (e.g. `$HQ_Region`, `$Reporting_Year`, `$Product_Line`)
- A **data type** (text, number, date)
- A **default value** (used when no override is provided)
- Optionally a **list of allowed values** (restricts what callers can pass)

Parameters live at the model level and can be referenced by any KPI, query, or dashboard in that model.

**When to use parameters vs fixed filters:**

| Situation | Use fixed filter | Use parameter |
|---|---|---|
| KPI always measures one segment | Yes | No |
| KPI is reused by different teams for their own region | No | Yes |
| KPI is embedded in a dashboard with a region selector | No | Yes |
| KPI is scheduled for snapshot and needs a consistent scope | Yes (or parameter with default) | Yes (with a meaningful default) |
| KPI is used in BI tools where users select a slicer | No | Yes |

**How to use a parameter in a KPI filter:**

1. In the KPI Business Builder, click **Add filter**.
2. Select the dimension (e.g. "Region").
3. Set the operator (e.g. "Equals").
4. Instead of typing a fixed value, switch the filter mode from **Fixed** to **Parameter**.
5. Enter the **parameter name** (e.g. `$Region`).
6. Enter the **default value** (e.g. "All" or "EMEA"). The default is used whenever the KPI is evaluated without an explicit override -- including scheduled snapshots.
7. The filter chip shows: "Region = $Region (default: EMEA)".

**Example scenario: One KPI, five regional teams.**

The company has a "Monthly Revenue" KPI. The global team wants ALL regions. EMEA wants only EMEA. Americas wants only Americas.

Without parameters, you would create 5 identical KPIs with different hard-coded region filters. With parameters:

1. Create one KPI: "Monthly Revenue".
2. Add a parameter filter: Region equals `$Region`, default "All".
3. The global dashboard evaluates it without overriding `$Region` -- gets all regions.
4. The EMEA dashboard passes `$Region = "EMEA"` -- gets EMEA only.
5. The Americas dashboard passes `$Region = "Americas"` -- gets Americas only.
6. Scheduled snapshots use the default ("All") and capture the global number.

One KPI definition. Multiple consumers. No duplication.

**Example scenario: Parameterised date range.**

Finance wants the same KPI evaluated for different fiscal years depending on the report:

1. Create a parameter filter on "Fiscal Year" with parameter name `$FY`, default "FY2025".
2. Year-end report overrides with `$FY = "FY2025"`.
3. Planning report overrides with `$FY = "FY2026"` (using forecast data).
4. The KPI definition stays the same.

**Important rules for parameters and scheduled snapshots:**

- Every parameterised filter MUST have a default value. If a KPI is scheduled for daily/weekly snapshots, the scheduler evaluates it without user interaction. Without a default, the evaluation would fail.
- Choose defaults carefully. The default determines what the scheduled snapshot captures. If you default to "All", your snapshot history records the global number. If you default to "EMEA", it only records EMEA.
- If you need snapshots for MULTIPLE parameter values (e.g. one for EMEA and one for Americas), create separate KPIs with different fixed filters, or set up multiple snapshot schedules with parameter overrides.

**Combining named lists and parameters:**

You can combine both in a single KPI. For example:

- Filter 1: Customer Name **in** [Strategic Accounts] (named list, dynamic)
- Filter 2: Region **equals** `$Region` (parameter, default "All")

This KPI measures strategic accounts in whichever region the caller specifies. The named list provides the "who" (dynamic membership), and the parameter provides the "where" (caller-controlled scope).

### Preview

Above the Preview button, a summary line shows a plain-English description of what the KPI will calculate based on your current selections. For example: "Average of Days to Deliver | for Last complete month | where Country = Germany". This updates live as you change the formula, time window, and filters.

Click **Preview** to evaluate the KPI against live data. The system compiles your business selections into a semantic query, routes it through the query engine, and returns:

- **Current value** -- the calculated number (e.g. "4.2 days").
- **Target** -- if you set a target, the target value is shown alongside.
- **Status** -- the preview shows the matched band's label, or the reason a status is unavailable. A row-security restriction shows a **Restricted** badge.
- **Trend** -- if trend is configured, an arrow shows improving/declining/flat.
- **Evaluation time** -- how long the calculation took (e.g. "Evaluated in 42 ms").

When you edit a saved guided KPI in either editor, preview and save use the same
target definition. If Tessallite asks you to specify a legacy target again,
choose a replacement target or enter the target expression you intend to use.

Percentile preview compares the value with the same calculation for each member
of the peer dimension. A z-score preview for an existing KPI uses its recorded
observations when your access permits them. A new KPI needs observations before
it can display a z-score. A failed target query displays an evaluation failure.
Fixed bands that score the KPI value directly can still show a status.

**Show SQL button:** After a successful preview, a **Show SQL** button appears next to the Preview button. Click it to reveal the semantic SQL that the system generated from your business selections. This is useful for:

- Understanding exactly what the KPI is calculating under the hood.
- Debugging unexpected values (inspect the WHERE clause, GROUP BY, or time boundaries).
- Communicating the KPI logic to a technical colleague.
- Verifying that filters and time windows are applied correctly.

The SQL shown is the *semantic* query (using model column names), not the final database-dialect SQL. The query router translates it to the correct syntax for your data source (PostgreSQL, BigQuery, Snowflake, etc.) at execution time.

### Advanced settings

Click **Advanced** to expand additional fields:

- **Description** -- a longer explanation of the KPI.
- **Display folder** -- organise KPIs into groups for the scorecard and BI tools.
- **Format** -- number formatting, chosen from the listed formats (currency, percentage, decimal, integer). The currency formats use the model's currency setting, for example `€1,500.00` for a `EUR` model.
- **Unit label** -- the unit displayed alongside the value (e.g. "USD", "%", "orders").
- **Historical snapshots** -- capture frequency and retention. A KPI has no schedule until you choose one. A z-score threshold needs a capture frequency.
- **Generated expression** (read-only) -- the technical expression the system generated from your selections.

Next to the **KPI name** is an optional **Display name**: the name users see. The KPI name stays the identifier that formulas such as `kpi("...")` refer to. To clear an optional field, empty it and save.

### Escape hatch: Open Advanced Editor

If you need capabilities beyond what the Business Builder offers (custom expressions, composite hierarchies, governance workflows), click **Open advanced editor** in the dialog footer. A warning appears: editing in the advanced wizard may detach the KPI from the guided builder if unsupported fields are changed. Click **Continue** to proceed to the full wizard.

---

## Creating a KPI (Advanced Wizard)

Click **Advanced KPI** in the KPIs panel header to open the 5-step wizard directly.

1. Open a model in Model Builder and click **KPIs** in the Toolbelt (left sidebar).
2. Click **Add KPI**. The wizard dialog opens.
3. Walk through the five steps:

### Step 1: Type and formula

- Select a **KPI type** (simple measure, ratio, variance, growth rate or moving window). To combine several KPIs into one score, create a **Composite score** in the guided builder. An existing composite KPI can still be opened and saved in the wizard; its value comes from its child KPIs.
- For a moving window, set **Window size**: the number of periods averaged. It is separate from the number of sparkline periods shown. Editing this field updates a wizard-generated moving-window formula. Custom formulas show their saved window with this control disabled; edit them in the formula editor. Period grain controls the calculation independently of the trend comparison period in Name & format.
- Select the measures that feed the expression. For ratio types, select numerator and denominator measures. For variance, select value and comparison measures.
- The expression is generated automatically from your selections. You can also edit it directly.
- The expression preview shows the formula that will be saved.

**Using templates.** Every template in the KPI gallery can be copied, whatever your measures are called. A template uses example measure names such as `Revenue` and `Revenue Target`; the gallery card lists the ones your model has no measure for under exactly that technical name. When you select a template, Step 1 shows a **Map Template Measures** section with one row per example measure. A row starts on your measure with exactly the same technical name when that measure is available in your current working scope; every other row starts empty. Choose the measure to use in each row, for example `Sales Amount` for `Revenue` and `Sales Budget` for `Revenue Target`. The expression is rewritten as you choose, here to `safe_div(measure("Sales Amount"), measure("Sales Budget"))`. Only measures available in your current working scope can be chosen. Live preview and **Create** stay unavailable, with a message naming the inputs still to map, until every example measure is mapped or you replace the expression directly or in the formula editor. Targets, thresholds and alerts are configured separately in the later steps or after creation.

### Step 2: Target and direction

- Choose a **target type**: no target, static value, from a measure, prior period value, or custom expression.
- If static, enter the target value.
- An automatic prior-period target follows the KPI formula when you edit and save it. For year-to-date revenue, it recalculates revenue through the same point in the prior year. For a growth KPI, it compares with the prior period's growth. If the target cannot shift the formula as a whole, saving and restoring a version are refused. Use a single period calculation inside `prior_period()` or select a target measure.
- With a grain reduction, carry-forward or an aggregate of aggregates, use the shifted calculation directly. A target such as `coalesce(prior_period(...), 0)` is refused with those settings.
- Choose the **direction**: higher is better, lower is better, or closer is better.

### Step 3: Thresholds

- Choose an **evaluation type**: value scale, percentage of target, absolute variance, percentage variance, z-score, or percentile rank.
- **Value scale** uses limits in the KPI's own units. Default limits follow the target and direction. Edit a band to save fixed limits.
- For **percentage of target**, enter band boundaries as percentages. An entry of 80 means 80% of target.
- If an older KPI shows 8000% where you intended 80%, open **Thresholds** and choose **Correct saved percentage scale**. Choose **Correct scale only** to preserve limits you set intentionally. If the KPI uses the old wizard boundaries (0, 50, 80 and 100), choose **Repair old wizard preset** to correct the scale and cover negative scores and scores of 100% or higher. Both actions keep the band labels and colours. Save the KPI to keep the correction.
- Start from a **preset** (standard 3-band, standard 4-band, tight tolerance, centred deviation) or configure custom bands.
- Selecting **Closer is better** for a KPI on **Value scale** switches its basis to **Percent of target** and uses the centred defaults. Other direction changes retain explicitly set bands.
- Each band has a label, a colour, a status, a min value, and a max value. Choose the status Good, Warning or Poor, or **No status** when the band only needs its label and colour. A new band starts without a colour or a status; it needs a label and a colour before you can save. Add or remove bands (up to 5) as needed. Bands cannot overlap: only the first band can leave its min value empty and only the last band can leave its max value empty. A KPI saved earlier with overlapping bands shows **Invalid threshold band configuration** until you correct its bands.
- Custom boundaries must fit the supported comparison range of 131,073 digits before the decimal point and 16,387 after it. Save and preview report a validation error for boundaries outside that range.
- **Reorder bands** using the up/down arrow buttons next to each band. Band boundaries are recalculated to stay contiguous when you reorder.
- **Pick a colour** by clicking the colour swatch next to each band. A popover opens with a palette of 12 curated colours. For advanced use, type a custom hex code (e.g. `#4CAF50`) in the text field below the palette.
- Enable **colour-blind-safe palette** if required.

### Step 4: Display and formatting

- Set the **display name**, **description**, and **display folder**.
- Choose a **number format**. Percentage converts a fraction such as 0.45 to 45.0%. Percentage as stored displays 45 as 45.0%. For Custom, enter a number specification such as `,.2f` for grouped numbers with two decimal places, or `.3g` for three significant digits. The value and target share the format and unit, in the scorecard and in Excel cells. With `g`, each Excel cell shows fixed or scientific notation to suit its own value, and Excel shows the exponent as an upper-case `E`.
- Choose a **visual presentation** (traffic light, gauge, bullet chart, RAG bar, progress ring, thermometer). Each option in the picker carries a one-line description of what it draws.
- Set **unit label** and **null display value**.

#### Choosing a visual presentation

Every presentation type plots the same underlying status, so the visual, the
coloured band, and the status badge always tell one consistent story. Pick the
shape that fits how people read the metric:

- **Traffic light** — a three-lamp signal with the lamp matching the status lit
  (green / amber / red). Best for a glance-and-go board where the only question
  is "are we good?" A band without a status lights one lamp in its own colour.
  Use when the exact number matters less than the state.
- **Gauge** — a circular dial with a needle over coloured threshold bands. Best
  for "percent of target" style metrics where people expect a speedometer feel.
- **Bullet chart** — a horizontal bar that grows to the value, riding over
  translucent band lanes, with a target marker at the threshold you must reach.
  Best for value-versus-target comparisons in a compact, dense layout.
- **RAG bar** — a solid red/amber/green track with a marker at the value. Best
  when the band the value falls into is the headline, not the precise position.
- **Progress ring** — a circular ring that fills toward the target and is
  coloured by status, with the percent shown in the centre. Best for completion
  or attainment metrics ("78% of goal").
- **Thermometer** — a vertical column that rises through the bands. Best for
  "how full / how high" metrics where a rising level is the natural mental model.

For an unclassified score beyond the configured bands, the bullet chart and
RAG bar extend the track in a neutral colour and plot the score there.
An outward-pointing marker indicates a score beyond the chart scale. Hover over
the chart for the original score, which is also in the chart's accessible description.

Avoid switching types card-to-card on the same board without reason; a
consistent shape makes a scorecard faster to scan.
- Configure **trend** settings: comparison period (day, week, month, quarter, year) and sparkline periods.
- Choose an **indicator type** (none, traffic light, gauge or scorecard).
- Select a **time dimension** (required for time intelligence functions). Only dimensions marked as a time dimension are listed, including marked timestamp columns.
- Choose an **aggregation mode** (automatic, aggregate first, row first, pre-aggregated, or aggregate of aggregate). If you choose aggregate of aggregate, additional fields appear: inner aggregation function, inner grain column, and outer aggregation function.
- Optionally set a **parent KPI** and **weight** for composite hierarchies.
- Configure **historical snapshots**: capture frequency and retention. A KPI has no schedule until you choose one. A z-score threshold needs a capture frequency.
- To clear an optional field (description, folder, unit label, format, parent KPI, weight), empty it and save.

### Step 5: Review

- Review the generated expression and target expression.
- Live validation shows whether the expression is valid, with error details if not.
- For an existing KPI, **Governance & history** shows its saved versions and available actions.
- Click **Save KPI** to create or update.

---

## Creating a KPI (Formula editor)

Click the **Formula editor** button (code icon) in the wizard title bar to switch to formula mode.

Very deeply nested calculations or unusually large rounding scales can exceed the evaluation budget. The preview shows a budget message instead of a number. Simplify the expression or reduce the rounding scale before saving.

- Write the KPI expression directly using the formula language.
- The **function picker** on the right lists all 21 available functions with descriptions and insert buttons.
- **Templates** let you choose a pattern and a model measure for each input. Select Use template to replace the formula once all inputs are selected. Switching modes keeps your selections. If a measure is renamed, the formula follows that measure when the list refreshes. If a selection becomes unavailable, reapply the template with available measures or edit the expression to resume preview and saving. Editing the expression directly replaces the template mapping.
- Live validation runs as you type.

Switch back to wizard mode at any time with the **Wizard mode** button.

---

## Editing a KPI

Click **Edit** on a KPI in the Toolbelt list to open its guided editor or the wizard. In the wizard, the measure pickers show the saved inputs for standard calculations. Use the formula editor for custom calculations. Click **Save** to record a new version.

Other KPIs refer to a KPI by its technical name, as in `kpi("revenue_growth")`. When you change the technical name, Tessallite updates those references in the other KPIs when you save. If the updated references would make KPIs depend on each other in a loop, for example when the renamed KPI's formula refers to a KPI that refers to it, Tessallite refuses the save and changes neither KPI.

The KPI list shows each KPI's value for its saved definition, including changes that are not yet deployed. After you save or delete a KPI, the list calculates every value again.

---

## Deleting a KPI

Click the delete icon next to a KPI in the Toolbelt list. A confirmation dialog warns about dependencies. For composite KPIs, delete children before the parent. If another KPI refers to it with `kpi("name")`, Tessallite names that KPI and refuses the deletion. Remove the reference first. If the current deployed model still contains the reference, save and deploy the corrected model before deleting the KPI. Unpublishing the dependent KPI leaves the reference in place.

---

## Certifying and deprecating

Modellers can use **Governance & history** in the guided editor or in the wizard's **Review** step.

The canvas **Undo** action can restore a KPI edit or deletion when Tessallite can verify the definition. If it cannot verify the previous definition, Tessallite still saves a valid correction or deletes the KPI and tells you that undo is unavailable.

- **Certify** marks the KPI as approved for organisational use.
- **Deprecate** marks the KPI as no longer recommended. Deprecated KPIs are excluded from the agent's context.
- **Revert** restores the selected version's definition, including its guided filters and time settings. If its parent KPI, target measure or calculation date dimension is no longer available in the model, or its formula or target expression names a KPI, measure or dimension that has since been deleted or renamed, the revert is refused and the current definition and history stay intact. Versions created before KPI history recorded guided settings are unavailable for revert because their original filters and time settings cannot be verified.

---

## Deploying a KPI

A KPI draft is available in the Model Builder for editing and preview. The Scorecard, Excel, Power BI, and the `$KPIs` catalogue use the deployed definition. Saving or reverting a draft leaves the deployed definition in effect until you deploy a model version that includes the change.

Save and deploy a model version that includes the KPI and its expression. Then click **Publish** in the KPI list. A composite KPI is valued from its children and can be published without a formula of its own. JDBC queries against `$KPIs` can return the newly published KPI immediately. Click **Unpublish** to remove it from BI catalogues while keeping the KPI and its version history.

Deploy refuses a model version in which a KPI refers to a KPI that the version does not contain, and shows examples with a count of any additional problems.

The deployed KPI keeps working while you edit the draft. Renaming or deleting a measure or dimension in the draft does not remove a deployed KPI from a restricted user's catalogue: the catalogue checks the deployed KPI's evaluation SQL against that persona's current model surface. The check includes referenced KPIs, composite children, and targets; any failed check withholds the KPI.

**Certifying and deploying are different things, and they are independent.** Certifying is a *governance* stamp ("this KPI is approved and trustworthy"). Deploying controls *visibility* to BI tools. A KPI can be certified but undeployed (approved, not yet published), or deployed but uncertified (published for early use, not yet formally blessed). Decide each one separately.

---

## KPI Scorecard

The KPI Scorecard is the **KPIs** tab in the Model Builder tab bar (alongside Canvas, Query, Model Health, and Analytics). It shows all KPIs in a model with their current values, status colours, trend arrows, and sparkline charts.

![The KPI Scorecard for ModelX. The summary bar reads 6 total KPIs — 3 Good, 1 Warning, 2 Poor. The Sales Performance folder shows Avg Transaction Value (bullet chart, $2,504.71, On Track), Gross Margin % (72.5%, On Track), and Net Sales (bullet chart, $141.5M, Near Target), each with a value, goal, gap-to-goal, and status badge.](../assets/screencaps/kpi-scorecard.png)

You can narrow the board several ways, and the filters combine:

- **Certification** — All, Certified only, or Deprecated.
- **Display folder** — show one folder, or all folders.
- **Indicator type** — show only the KPIs with one indicator type: None, Traffic light, Gauge or Scorecard.
- **Viewing as persona** — preview the board exactly as a chosen persona would see it. KPIs whose value, child, or target cannot bind under that persona drop out of view, so you can confirm what each audience is allowed to see before you publish. Choose "Default (no persona)" to see everything you are allowed to see.

Click a KPI card to open it in the wizard.

**The gauge always agrees with itself.** On a card with a gauge, the needle, the coloured band it sits in, and the status badge (the RAG light) always tell the same story — the platform plots all three from one position the server worked out, so the needle can never land in a green band while the badge shows red. This holds even for "lower is better" KPIs and for percentile or z-score thresholds, where the good and bad ends are reversed.

---

## Snapshot scheduling

In Step 4 of the wizard, or under **Advanced options** in the guided builder:

1. Under **Historical snapshots**, select a **capture frequency** (hourly, daily, weekly, monthly or quarterly). **No snapshots**, the setting for a new KPI, turns the schedule off.
2. Set the **retention** (how many snapshots to keep, 7 to 365).
3. The system stores the cron schedule internally. You never need to write cron expressions.

Snapshots are captured by the scheduler service and stored in the `kpi_snapshots` table.
A user who can see a KPI can see its complete saved history, including snapshots recorded before the latest deployment. A user who cannot see the KPI cannot see its history. The current KPI value is evaluated through the governed query path.

Trend compares the current value with a saved observation near the selected comparison date. For example, **vs month** looks near the same date last month. If there is no qualifying observation, the trend shows **Insufficient Data**. Keep enough history to cover the comparison period. The trend comparison and z-score use their own history regardless of the sparkline length.

---

## Tips and best practices

**Formula selection:**

- Start with the simplest formula type that answers your question. "Single measure" covers most KPIs. Only reach for ratio, composite, or compare-periods when you genuinely need two values combined.
- If you need percentage change over time, use the time calculation (Percentage change or YoY growth %) rather than building a ratio between current and prior period measures. The time calculation handles the time-shifting automatically.
- For rate-based KPIs (conversion rate, defect rate), decide whether the source data already stores a rate (then use single measure with average aggregation) or whether you need to divide two counts (then use ratio).

**Time windows and time calculations:**

- Always set a time window unless you genuinely want an all-time cumulative.
- For rolling comparisons, make the time window wider than the comparison offset. A YoY growth KPI needs at least 13 months of data in the window.
- "Last complete month" is almost always safer than "Last month" for reporting. It avoids partial-period distortion.
- A moving average selects exactly N calendar periods. Missing period values are skipped without reaching into an older period. Check that your time window includes the periods you intend to average.

**Filters, named lists, and parameters:**

- Use `safe_div()` in the advanced editor for all division to avoid divide-by-zero errors.
- For KPIs shared across teams, prefer parameters over hard-coded filters. One KPI definition with a `$Region` parameter replaces five region-specific KPI clones.
- Use named lists whenever you find yourself typing the same set of values into multiple KPIs. The named list becomes the single source of truth.
- "Top N" named lists are ideal for concentration analysis. Combine "in Top 10" and "not in Top 10" filters on separate KPIs to see head vs tail behaviour.
- Combine multiple filters with care. Filters use AND logic: "Country = Germany AND Segment = Enterprise" means the KPI only includes German enterprise customers. If you accidentally over-filter, the KPI may return null (no matching data).

**Performance and evaluation:**

- Use the **Preview** button frequently while building. It catches configuration errors early.
- Click **Show SQL** after preview to verify the generated query makes sense.
- For composite KPIs, create child KPIs first, then create the parent with `kpi("Child1") * literal(0.5) + kpi("Child2") * literal(0.5)` in the advanced editor.
- If a preview returns null, check: (1) does the time window cover dates that actually have data? (2) do the filter values exist in the data? (3) is the measure populated for the filtered slice?

**Governance:**

- Certify KPIs once they are validated and approved for organisational use.
- Use display folders to group related KPIs (e.g. "Finance / Revenue", "Ops / Delivery").
- Add descriptions explaining the business meaning, not the technical formula. "Percentage of orders delivered within 5 business days" is better than "SLA compliance where days_to_deliver <= 5".

---

## Related

- [KPIs (concept)](../concepts/kpis.md) -- full conceptual reference including expression language, scorecard, alerts, and agent integration.
- [Define Measures](define-measures.md) -- create the measures that KPIs reference.
- [Named Queries](named-queries.md) -- MDX Named Sets, Tessallite Named Lists, and Named Queries (reusable dimension member selections and governed queries).
- [Usage & Downstream Assets](usage-downstream-assets.md) -- record downstream consumers and review observed table usage.

---

← [Named Queries](named-queries.md) | [Home](../index.md) | [Data Preview →](data-preview.md)
