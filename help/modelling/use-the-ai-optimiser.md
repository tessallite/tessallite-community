---
title: "Use the AI Optimiser"
audience: modeller
area: Modelling
updated: 2026-12-15
---

## What this covers

Use **Aggregates → Smart Builder** in Model Builder to find opportunities from recorded report patterns or to run the AI advisor. Both use the published model. The optimiser plans over recorded grains, including the grouping and filter columns, and chooses within the configured limits. The query router decides whether a built aggregate can answer a particular report.

Day-to-day usage comes from successful governed report queries still valid on the published model. A draft edit has no effect on planning until deployment. When a deployed definition change makes an older report invalid, running the valid report again gives the optimiser fresh evidence. Failed queries, metadata discovery and maintenance calls stay out of demand.

---

A change of access, such as a persona's fields, a data tag or a row rule, does not touch the recorded activity and does not make publishing slower. Recorded activity only helps the optimiser choose what to build. What a person may see is decided each time they run a report. For example, after you hide **Margin** from the Sales persona, Sales users can no longer ask for it, while older questions about **Margin** simply lose weight with age.

Renaming a conformed dimension or changing its fact-group binding does affect recorded activity, because the same name now means something else. Reports in unchanged fact groups keep their activity. An older acceleration suggestion using a changed shared name stops counting as current demand; its historical totals remain. Submit a valid suggestion again to record current demand.

Only successful, valid report queries contribute to automatic optimisation demand. This includes reports from BI tools, Excel, applications, the Agent and scheduled KPI evaluations. Queries rejected for unknown or forbidden fields, and queries that fail during execution, remain in error history but do not count as demand. Hierarchy previews, metadata discovery, pocket refreshes and dry-runs, security simulations, and named-set previews and refreshes are maintenance work, not report demand. You can filter explicitly labelled maintenance calls in query history using the Maintenance origin. A service account alone does not make a report internal maintenance.

## Pocket recommendations

Pocket recommendations use the same configured demand window as the sweep.
They rank by source demand covered, then raw rows; they have no ROI score.
The optimiser merges values or relaxes high-cardinality filters, and proposes
one whole-model copy when the model fits the row limit (default 5,000).
Manual and unclassified pockets remain protected from automatic replacement.
The suggestions panel shows demand, estimated rows and storage; Diagnostics
explains merging and rejected demand. Served hits stay separate.

## Find opportunities from report patterns

1. Open the published model in Model Builder and choose **Aggregates → Smart Builder**.
2. In the pattern-based section, click **Find opportunities now**. This runs a build sweep. It can create summaries within the model's limits.
3. Read the result message for the number of candidates found and summaries created, or any reported errors. Open **My Aggregates** to see the builds. To inspect layouts before running a sweep, use the separate demand preview below.

For example, run several live sales reports by region so the optimiser has workload to consider. If it creates a summary, rerun the original report without a forced route and check its route and reason.

Use [manual configuration](configure-aggregates.md) when you know the exact grain you want. Use the advisor's **Preview only** when you want to inspect what an AI check would propose before it applies changes.

---

## Previewing demand builds

In **Smart Builder → Pattern-based**, choose **Preview demand candidates** to see
what the optimiser plans to build from the model's recorded demand. A reserve
can be built if a chosen build fails or an equivalent aggregate already exists
and the reserve still saves time. For example, if the optimiser proposes an
extra weekly summary that you do not want to store, choose **Dismiss** on that
row. The definition appears as disabled in **Aggregates** and the optimiser
skips that layout on future sweeps. Other candidates remain eligible for
automatic creation. Refresh the preview if the plan changes while it is open.

Each row lists the measures the summary will store. When the model's
**Include all measures** setting adds measures that no recorded query asked
for, the row also names the requested ones, and a dismissal records the full
stored set. Changing that setting changes the candidates, so refresh the
preview before dismissing.

Demand planning requires complete source statistics. If the preview or
**Find opportunities now** reports missing statistics, ask a tenant
administrator to collect them for the model's source.

## Running the AI advisor (Smart Builder)

You need authoring access to a deployed model with aggregations enabled and an available language-model configuration. Deploy any model changes first. Run representative reports so the advisor has recorded queries to analyse.

### Save before you run

Open **Aggregates → Smart Builder → AI-powered**. If **Let AI suggest summaries automatically** is off, turn it on without saving yet. This unlocks **Preview only (show suggestions without creating)**. Choose **Preview only** to inspect suggestions; turn it off and use **Require review before applying** to approve suggestions individually. New AI configurations require review by default.

Choose the mode before saving. **Save settings** is available only when something has changed. Save all changes together and wait for confirmation. Smart Builder blocks **Run AI check now** if you have unsaved changes.

### Minimum confidence

Each recommendation carries a **confidence** score between 0 and 1. The **minimum confidence** setting (default 0.5) filters out anything the advisor is unsure about — low-confidence suggestions are still written to the run's decision log for transparency, but they are not offered as actions. Raise the threshold to see only the advisor's strongest calls; lower it to see more, including speculative, suggestions. Start near the default and adjust once you see how the advisor behaves on your model.

### Require review before applying

New AI advisor configurations require review by default. For individual review, turn on **Let AI suggest summaries automatically** if needed, turn off **Preview only**, then turn on **Require review before applying**. If you changed anything, click **Save settings** once and wait for confirmation. Click **Run AI check now**. The advisor registers accepted suggestions as aggregates marked **Awaiting review** in **My Aggregates**. Open one marked **Awaiting review**, select **Approve recommendation**, and save. The scheduler can then build it, or you can start the first build with **Refresh now**. Waiting proposals have no stored rows, count as recommendations in Diagnostics, and leave the demand optimiser free to build the grains it needs. If an active aggregate already stores everything a proposal would, for example because the demand optimiser built it while the proposal waited, approval is refused with the name of that aggregate and nothing new is built; retire the proposal instead. If an aggregate of the same grain is still being built, approval is refused until that build finishes.

To build eligible AI recommendations automatically on future runs, switch off **Require review before applying** and save. A modeller can change this setting for their model. Automatic builds use the model's existing limits and the same correctness and security checks as other builds. These settings apply to the AI check. **Find opportunities now** runs the pattern-based sweep separately.

### Preview only

Turn on **Let AI suggest summaries automatically** if needed and select **Preview only** before saving either change. If you changed anything, click **Save settings** once and wait for confirmation. If both switches are already on and saved, skip the save. Click **Run AI check now**.

The advisor reads your query history, calls the language model and records the run. Proposed actions appear as skipped. The check leaves aggregate definitions, tables and routing unchanged.

### Inspect the recommendations

In Model Builder, open [Diagnostics](view-diagnostics.md) and choose **Optimisation**. In the **Optimisation Log**, find the **AI** row by its start time and **Dry run** label. Wait for **Completed**, then click the row to expand it.

Under **Recommendations**, check each proposal’s status, grain, measures and rationale when supplied. The **Decision Log** records how the advisor evaluated candidates, including why it did not select some of them. If the recommendation count is zero, look for decision entries or analysis notes. Inspecting a preview neither approves nor executes any proposal.

For example, after running sales reports by region, open **Smart Builder → AI-powered**. Turn on **Let AI suggest summaries automatically** if needed and select **Preview only** before saving either change. If anything changed, click **Save settings** once and wait for confirmation. Otherwise skip the save. Click **Run AI check now**. Open **Diagnostics → Optimisation** and expand the completed **AI** dry run for that time. If it proposes **Revenue** by **Region**, check that the status is `skipped`, compare the grain and measure with your report and read the rationale. Check the **Decision Log** for alternatives the advisor rejected and why.

Saving these settings also changes scheduled AI checks. If suggestions were off and you only wanted a preview, return to **AI-powered** after inspecting the completed run. Restore the previous preview setting first, then turn off **Let AI suggest summaries automatically** and click **Save settings**.

To review new suggestions as recommendations awaiting approval, follow **Require review before applying** above. The workload may have changed, so the suggestions can differ.

### Keeping the language-model bill in check

Every advisor run sends your query patterns to a language model, and language
models charge by the *token* — roughly, by the amount of text in and out. Two
limits protect you:

- **Per run.** If one run's prompt would be too large to send, the run stops
  before the model is called and tells you to narrow the model or shorten the
  lookback window. You are never charged for a call that was always going to be
  refused.
- **Per day.** Set **AI optimiser daily token budget** (Model Settings → AI
  optimizer) to cap what the advisor may spend on this model in a single UTC
  day. Tessallite reserves each run's prompt plus the provider configuration's
  maximum output before calling the provider, while completed runs record their
  actual input/output usage for audit. When the provider configuration has no
  output limit (**Max Tokens** empty, the default), only the prompt can be
  reserved: one answer may then go over the cap, and the next run stops. Set a
  limit there to keep the cap strict. A run whose reservation would go over
  the cap stops **before** calling the provider and says so. Leave it at 0 for
  no limit. This budget is separate from the conversational agent's, so a busy
  advisor cannot eat the chat allowance.

### How the optimiser decides what to build

Every candidate, whether from recorded misses, the AI advisor or the cold-start
planner, is valued the same way: the query time it would save over recently
recorded queries (recent queries count more), less the time spent refreshing
it. No price is used. Smaller aggregates do not win just for being small:
below 10,000 rows every aggregate answers equally fast.

The optimiser works from grains, not from individual queries. A grain is the set of columns a query groups and filters by, plus the columns of any row-security rule applied to it. Fifty different reports that total sales by region and month are one grain, whichever persona ran them: a persona's filters are already part of each query it runs. An aggregate belongs to the model, not to a persona: it serves every persona's queries, and each persona's field access, row security and default filters are applied when it is read. Deciding what to build is analysis of the recorded queries and the published model only. The optimiser does not rerun the reports to decide what to build. Whether a new aggregate serves its queries is read later from the queries it answers, and one that serves nothing is retired.

Grains an aggregate already answers are left out. For the rest, the optimiser chooses between narrow aggregates, one per grain, and a wider one that covers several grains. Narrow aggregates answer faster, so they are used when they fit the number of new aggregates one run may build (**Auto-create cap per run** under Model Settings → AI optimizer, 1 by default). When they do not fit, the wider aggregate that saves the most query time is built first. A wider aggregate can cover any number of grains while its estimated size stays within the joint cardinality limit, and it stores the measures each of those grains asks for. The plan builds no more new aggregates than the cap. Its preview lists the chosen candidates first, then reserve candidates: if a chosen build fails, or an equal aggregate already exists, the next reserve is built in its place, but only while it still saves query time given the aggregates serving at that point (a new aggregate can retire an older one when the model reaches its aggregate limit). Each reserve is valued on its own against the aggregates already serving, so a failed wide build still leaves the narrower reserves to choose from.

Example: reports total sales by region and, separately, by product. With a cap of 2, the optimiser builds a region aggregate and a product aggregate. With a cap of 1, it builds one region-and-product aggregate that answers both. Pitfall: raising the cap gives faster queries but more aggregates to store and refresh.

Choose a workflow according to the evidence you want to use. Each has its own controls.

- **Smart Builder → Pattern-based** uses recorded demand. **Preview demand candidates** lets you inspect or dismiss a layout. **Find opportunities now** runs the model sweep and can create aggregates up to the **Auto-create cap per run**.
- **Aggregates → Predictive** uses source statistics to plan summaries even before the first report runs. Preview the candidates, set **Maximum count** and **Maximum storage (bytes)**, and approve individual predictions with **Build selected**. See [Predictive Aggregates](predictive-aggregates.md).
- **Smart Builder → AI-powered** uses the language model to propose grains. **Create up to N new summaries per check** limits creation. The AI preview and review settings apply only to AI checks.

The AI sees the model's structure and the recorded query patterns, each with the columns of any row-security rule applied to its queries, but no table sizes or build costs. It is therefore asked for candidates, not for a final choice: the exact grain of each recurring pattern, and combined grains that answer several patterns with one table. The optimiser estimates each candidate's size and refresh cost and chooses within the limit. The decision log records why candidates were rejected or left out, including proposals containing a declared key or spanning fact groups.

The optimiser builds a new aggregate only when it improves the queries it
serves by at least the **replacement margin**. The margin tunes itself: once
three of the model's builds have been measured, it rises if past predictions
overstated the saving and falls if they were accurate. A build is measured by
comparing each query's time on the new aggregate with its usual time before
the build, on the source or on the aggregate that served it then, less the time
spent refreshing the new aggregate. Queries that never ran before the build are
not counted.

The optimiser also replaces aggregates, at most two per sweep by default: it
merges small aggregates into one, or drops the dimensions its queries no longer use, all in one step; an unused finer date level gives way to the coarser level the queries use, for example day to month (when nothing else can be dropped, tiny dimensions are dropped last). The new aggregate is built first. Once it is ready, the next sweep retires the old ones. No report has to run again for this. A question that an old aggregate used to answer is now answered by the new one. If nobody uses the new aggregate for a long time, it is retired like any other unused aggregate. Protected aggregates are never replaced, and aggregates you
switched off are never switched back on.

How merging works: a merged aggregate holds every dimension and every measure of the aggregates it replaces, so it answers all of their queries. The optimiser tries each pair of aggregates over the same facts whose combined table stays within the size limit, and also grows each pair into a group: it adds the other aggregates over the same facts one at a time, those that add the fewest dimensions first, as long as the combined table stays within the limit. A merge is made only when it saves more time than the aggregates it replaces, including their refresh time. Example: three aggregates by channel, one each for revenue, quantity and margin, become one aggregate by channel with all three measures, refreshed once instead of three times. As soon as the combined aggregate is built, the three old ones are retired, and a report of revenue by channel reads the combined one. The optimiser picks a good merge, not necessarily the best possible one: finding the best grouping would mean trying every combination, which costs too much.

How dropping dimensions is built: the smaller aggregate is made from the old one, not from the source. The storing database adds up the old aggregate's rows to the coarser grain in one statement, so the source is not read and the build takes seconds. Totals, counts, minimums and maximums add up exactly this way. An average, a percentile, a standard deviation or variance, a distinct count or a calculated value cannot be rebuilt from the old aggregate's stored figures, so an aggregate that stores one of these is built from the source as usual. The old aggregate must also read the same tables as the new one would. When a dropped dimension comes from a table the new aggregate would not join (for example, a separate region table), the old aggregate's rows passed through that join, which can drop or repeat fact rows, so the new one is built from the source. Dropping a column of a table the new aggregate still reads, such as the day level of a date table whose month it keeps, is rolled up. The new aggregate holds the same data as the old one, so it shows the old aggregate's last refresh time until its own next refresh. Example: an aggregate by channel, month and day (channel on the sales table, month and day on the date table) whose queries only ever group by channel and month becomes one by channel and month; its revenue total for channel A in March is the sum of the old aggregate's daily totals for channel A in March, and the lifecycle log's `created` row names the aggregate it was rolled up from.

To see an aggregate's measured saving as money, set your own rate under Model
Settings → AI optimizer:

| Setting | What it means |
|---|---|
| Source cost unit | How your source bills you: per terabyte scanned, or per hour of source query time. Leave it at none to show no money. |
| Source cost rate | What one unit costs you, in your currency. |

The rate only labels a saving; it never changes which aggregates are built.
Tessallite ships no vendor prices.

The money figure on an aggregate's card counts every run the aggregate served,
including the parts of complex SQL statements, so it can differ from the saving
in [Usage Analytics](usage-analytics.md), which counts user queries only.

### What the advisor sees

The advisor sees dimensions and measures as codes such as `D004` and `M002`. Names, display names, data types, expressions and source records stay in Tessallite. The provider sees dimension classes, date roles, fact groups, hierarchy order, and the frequency and cost index of recorded query patterns. In **Include all measures** mode, Tessallite sends no individual measure codes.

### Only one run at a time

An AI run holds a per-model lock while it works, and it runs in the background — you get an immediate acknowledgement and a visible row rather than a frozen screen. The row appears as "queued" for a moment while the run is handed to the background worker, then turns to "running". Being queued means the request is already saved: if the service restarts before the run starts, it is picked up and started afterwards rather than lost. If a run is already queued or in progress — whether you started it or a schedule did — starting another is rejected with an "AI run in progress" message instead of running two at once. Wait for the current run to finish, then try again.

### Rate limits for agent suggestions

The agent's "suggest an aggregate" tool calls the optimizer's suggestion
endpoint. Tessallite applies no request limit to that endpoint by design: a
second, in-product quota would have to be tuned for every deployment and would
fail calls that the platform could serve. Each suggestion only adds weight to
the demand row for that shape, so repeated calls do not create aggregates.

Recommended practice for system administrators:

- Limit the agent's language-model usage at the provider, per API key: set a
  requests-per-minute and a tokens-per-day limit on the key that Tessallite
  uses. That caps how often an agent can call any tool, this one included.
- Use a separate API key for each environment (production, test), so a busy
  test environment cannot use up production's allowance.
- Keep the conversational agent's and the AI optimiser's daily token budgets
  set (Model Settings), as a second limit inside Tessallite.
- Where Tessallite runs behind your own API gateway or load balancer, apply
  per-client request limits there.

---

## Related

- [View Diagnostics](view-diagnostics.md)
- [Manage Aggregate Schedules](manage-aggregate-schedules.md)
- [Configure Aggregates](configure-aggregates.md)
- [Aggregates (concepts)](../concepts/aggregates.md)

---

← [Scheduler Dependencies](scheduler-dependencies.md) | [Home](../index.md) | [Usage Analytics →](usage-analytics.md)
