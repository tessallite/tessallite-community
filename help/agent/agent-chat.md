---
title: "Agent Chat"
audience: analyst
area: agent
updated: 2026-12-15
---

![Live Agent Chat workspace for a project.](../assets/screencaps/agent-chat.png)

## What this covers

Agent Chat lets a user ask questions about project data in natural language. It uses the project agent configuration, the approved model context, glossary terms, model personas, and judge rubrics to plan queries and explain results.

If a query, KPI evaluation, or named-set preview returns values from a tagged field, Agent Chat shows the governed result and a sensitive-data notice. It skips the AI summary and judge for that answer. The same safe display is used when the result's source columns cannot be verified.

## Getting started

In an empty conversation, choose a model to see any example questions its modeller has provided for your access. Select a question to put it in the message box. You can edit it before sending. If Agent Chat cannot load the project settings, choose Retry.

In the web app, open Other model contexts to review selections for other models available to the agent. If a selected model disappears, Agent Chat keeps your choices. Wait for the model to return or use the warning to clear its fact group or persona. Clearing a fact group also clears that selection in Model Builder.

Ask "Who are you?" for the agent's configured role, "How can I use you?" for guidance and configured example questions, or "What does this model represent?" for the current model's purpose and analytical capabilities. If that context is missing or unavailable for your access, the agent says so.

Ask "What other models are available?" to list the models you can select in this project, with the current model marked and a short purpose where available. Select another model before asking about its data. These introductory questions do not run data queries.

## How scope is chosen

The agent can use models enabled for the project and available to you. Each model applies its own persona, row filters and column restrictions.

A conversation can be set to one model, for example from the model selector in the Excel add-in. Ordinary questions then use that model. A composite measure can also read its other models, each under its own access rules. If that model is not enabled for the agent, the agent tells you so instead of answering from a different model; a modeller can enable it under Agent Setup, or you can pick an enabled model and ask again.

Only the Excel add-in starts a new conversation when you open a saved chat with a different model or persona selected. It tells you when this happens. To continue the old chat, select its model and persona first.

In the web app, opening a saved chat restores its model and persona selections. The standalone client also opens the selected conversation with its saved model choice. Check the selection before asking your next question.

## Conversation controls

- **New conversation** starts a fresh thread with its own memory window.
- **Conversation list** lets users return to previous work.
- **Model and persona** sit side by side in the web app’s page header. Choose the model first; the persona list then shows the personas you may use with it. If only one persona is available to you and it is the one applied by default, it is shown as a fixed value instead of a list. Both can be set before the first question.
- **Trace and citations** show which model objects, glossary terms, and query steps influenced the answer. Click a citation to see the field definition, route, filters and grouping. A measure shows a value only when the answer returned one complete row with an unambiguous figure, including for answers saved earlier. An earlier answer that did not record both shows the citation without its value. For grouped answers with multiple rows, check the table. The citation identifies row security and persona defaults without revealing private rules. A cache hit identifies the original route and reports freshness when available. A combined answer that reused parts from the result cache says so and is not shown as live data. Definitions show published descriptions only. Older citations may omit the description. Hover over the route badge or open the trace to see why the router chose that route. A "view technical trace" link inside that panel opens the same detailed trace shown for the whole answer. The answer trace opens on the right. It starts with a short summary of how the answer was produced: where the data came from, the measures and dimensions used, and the time taken. The technical sections follow (reasoning, semantic query and SQL) when the project shows them. The information icon explains each part; the arrows button widens the trace to the full screen and narrows it again.
- **Judge verdicts** flag whether the answer passed the configured quality rubric.
- **Waiting and stopping** — while an answer is being written you see "Thinking...". If nothing arrives for about twenty seconds the message changes to "Still working on the answer", which means the request is alive and only slower than usual. Stop keeps the text already shown in this view and asks the service to stop the turn. While Stop is pending, leave the chat open so it can confirm the result. Reopening a stopped turn shows the stop notice. If the answer was already saved, its review finishes and the saved result takes precedence. After a reload or connection loss, chat checks unfinished answers and pending reviews while the page is visible and online. If the service was interrupted before the answer was ready, you see a connection error with **Retry** and your question back in the message box.
- **Visuals and data** show polished Tessallite-themed ECharts by default, with the data table kept in its own expandable section. A chart with only positive values starts at zero. A chart with only negative values ends at zero. Mixed values span both sides of zero. Diagnostics such as thought summary and generated queries stay collapsed until opened.

If model number formats are unavailable, a warning appears beside the answer and the data table shows the returned values.

Chart tooltips and value cards use the model's number formats when available. If a requested pie chart is missing a value for any member, the answer shows the result table. Chart categories and series distinguish SQL NULL, empty text and literal values that would otherwise have the same label. Native Excel charts use those captions in the worksheet result table and chart data.

When the chat needs to build an automatic chart, it uses the model's confirmed dimension and measure roles. A connector-resolved date or timestamp can produce a trend line. Other dimensions, including SQL Server row versions, are shown as categories. Automatic charts identify when they omit measures. If a column's role is unknown, the chat and Excel answer window show the result table with an explanation. When several returned rows share the same axis and series values, a chart keeps them apart by their other governed dimensions; if nothing tells them apart, the result table is shown with an explanation, and no value is merged or overwritten.

When you copy a preview or partial table, the clipboard text starts with **Partial result** above the column headers. A chart image exported directly from chat carries the same label when the answer is partial, the chart shows a preview, a series is hidden, or the chart is zoomed to a selection.

Copied tables prefix text values that a spreadsheet could convert, such as `0042` and `2.0`, with an apostrophe. A plain-text destination can show the apostrophe as part of the value.

When a saved answer has unknown completeness, the copied table and exported chart image both say **Result completeness is unknown**.

## Writing effective questions

Ask in business terms first: "What changed in April margin for EMEA?" is better than starting with table names. If the answer is ambiguous, add grain and filters: region, date range, merchant category, fiscal period, or persona. The agent can plan multi-step answers, but it is still governed by the semantic model; undefined measures need to be created in Model Builder first.

Select a deployed median or percentile measure normally. The assistant uses its
declared aggregation for the returned value and filters on that value. Draft
changes to the aggregation take effect after deployment.

If you have modeller or admin access, you can ask for an aggregate for named measures and dimensions. Chat submits the request to the Optimizer and shows the model, measures, grain, weight, and validation result when known. Each accepted request counts toward query demand, including repeated requests. The Optimizer applies its normal build rules later.

For time groupings, the answer may show a returned date or year and quarter under a shorter period label. When a label changes a returned value, the Diagnostics section shows the presentation rule once. The label changes how the result is displayed; it does not add a calculated measure.

## Kinds of questions, with examples

The agent recognises the kind of question you ask and shows the answer in the way that fits it. You do not need to name the kind. Ask in your own words. The examples use a sales model: put the figures and fields of your own model in their place.

| Kind of question | Example | How the answer is shown |
|---|---|---|
| One figure | "What was revenue last month?" | One large number. |
| Several figures side by side | "Show revenue, margin and order count." | A row of large numbers. |
| One figure split by a field | "Revenue by region." | A bar chart, one bar per region. |
| Several figures split by a field | "Revenue and margin by region." | Bars grouped per region. |
| The best or the worst | "Top 10 customers by revenue." | Horizontal bars, longest first. |
| Parts of a whole | "What share of revenue came from each channel?" | A pie chart when there are few parts and they add up to 100%. Otherwise bars. |
| One figure over time | "Revenue by month." | A line chart. |
| Several figures over time | "Revenue and margin by month." | One line per figure. |
| One figure over time, split by a field | "Revenue by month for each channel." | One line per channel. |
| One figure by two fields | "Revenue by region and channel." | Stacked bars, or a table when there are many cells. |
| A list of things that meet a condition | "Which merchants sold more than 50,000?" | A table. |
| The meaning of a word | "What does net revenue mean?" | The model's own definition, word for word. No query is run. |

### More kinds of questions

The agent also understands these. They are answered with the same charts, or with a table.

| What you want to know | Example |
|---|---|
| How something changed | "How did revenue change versus last month?" |
| How you are doing against a target or plan | "How are we doing against budget?" |
| One figure divided by another | "What is our average order value?" |
| How many different things | "How many customers bought last month?" |
| Two named things compared | "Compare online and in-store sales." |
| A pattern in the calendar | "Which weekday has the highest sales?" |
| A total that keeps adding up | "Show cumulative net sales by month." |
| A smoothed trend | "Show the 3-month moving average." |
| The best within each group | "Top 3 categories in each channel." |
| Values far from the usual | "Which merchants have unusual sales?" |
| Things that did not happen | "Which merchants had no sales in April?" |
| How fresh the data is | "How up to date is the sales data?" |

### Figures from different lines of a model

A model can hold several lines of figures, for example payments and targets. You can ask for figures of two lines together, such as "Show settled amount as a percentage of target amount by month". This works when both lines are recorded by the field you ask for. See [Questions Across Fact Groups](../querying/questions-across-fact-groups.md).

### What is always true

- Every number in an answer is calculated by the governed query service. The agent never works out a number itself.
- Charts, tables and their exports distinguish members with the same spelling. When you insert a native Excel chart, its worksheet uses the model's number formats at Excel's native precision. If insertion runs a new extraction, Excel uses the formats supplied with those rows. The add-in shows a notice when the extraction cannot verify the formats or the units in a currency or literal unit format.
- When a chart would be hard to read, for example too many bars or slices, the agent shows a table.
- A question that fits none of the kinds is still answered, as a table.
- If the model does not hold what you asked for, the agent says so. It does not answer a different question.
- If the data behind a model cannot be reached, the agent says the data source is not available. Asking the question in other words will not help. Try again later, or ask your administrator to check the model's data connection.
- If the query takes too long and the data source stops it, the agent says so. Asking the question in other words will not help. Try again, or ask for a narrower result, for example a shorter date range or fewer columns.
- A running total is described as the total up to a named row, in the order it was calculated. The agent states a grand total only when the query returned one.
- A ratio or share returned as a decimal, for example 0.89, is stated as returned. The agent does not turn it into a percentage itself; ask for a percentage and the query returns one.

### Changing how a kind of question is answered

A modeller can change the chart, the instructions and the wording used for each kind of question, and can add new kinds for a project. This is done under Tenant Administration, Projects, your project, Project settings, Conversational agent, Query shapes. See [Query shapes](query-shapes.md).

## Mathematical calculations

Ask for a calculation in ordinary language. Name the model field, the operation,
and the grouping you want. These examples also apply to the Excel **Ask** pane.
Replace the example field names with fields in your selected model.

| What you want | Example question | What to check |
|---|---|---|
| A positive size, ignoring the sign | "Show the absolute value of net adjustment by month." | An adjustment of `-12` has an absolute value of `12`. This does not change the stored adjustment. |
| Rounded figures | "Round revenue to two decimal places by region." | Rounding changes the returned calculation, not just its display format. |
| A square root | "Show the square root of total units by product." | A total of `81` gives `9`. A real square root needs a non-negative input. |
| A power | "Show total units squared by product." | A total of `9` squared gives `81`. Say whether to square the total or each underlying value: they are different calculations. |
| A logarithm | "Show the natural logarithm of revenue by month." | Natural logarithms use base *e* and need a positive input. Ask for "base 10" when that is what you mean. |
| A trigonometric value | "Show the sine of the angle in degrees by sample." | State degrees or radians. For example, the sine of `30` degrees is `0.5`. |

The agent asks the governed query services to calculate the result; it does not
work out the answer in chat. Your model's access rules still apply. Open the
answer's trace to check the fields, grouping and filters used.

For a calculation you want to reuse in reports, ask a modeller to define a
[calculated measure](../modelling/calculated-measures.md). For example, defining
a ratio once avoids different reports using different denominators.

### Random values

Ask "Return a random value between zero and one" for a query-time random value,
or specify a normal distribution's mean and standard deviation when you need
one. A new execution can return a different value; random values are not stable
identifiers, saved business facts or reproducible report baselines. Persistent
seed controls are not offered.

### If a calculation cannot be answered

Check that the named fields exist and that their values suit the operation.
Division by zero, the logarithm of zero, or a real square root of a negative
number needs a business rule, not a guessed answer. State the intended handling,
such as excluding zero denominators. Function availability also depends on the
connected source. The answer should explain a failure rather than substitute a
different calculation.

## How ambiguous terms are resolved

Sometimes a word in your question could mean more than one field. "The UK" could be the customer's country, the other party's country, or the country of the bank account. The agent picks one field, in this order:

1. A field with exactly that name.
2. A glossary term with exactly that name.
3. An alias that an administrator mapped to a field.
4. The field whose description is closest to your question.
5. The glossary entry closest to what you seem to be asking.
6. If several fields still fit equally well:
   - the field it used for the same word earlier in this conversation;
   - then the field with the shortest name, comparing the start of the name first and the end second;
   - then the first one in alphabetical order.

The agent asks you a question only when none of the fields can answer at all.

It never adds the other fields as extra columns or filters, and it uses the same field everywhere in one answer, in the grouping and in the filters alike. When it had to choose, the answer tells you in one sentence which word it interpreted, which field it used, and which other fields could also fit. If that is not what you meant, name the field you want in your next question.

## Amounts in more than one currency

Some money or payment amounts are recorded in several currencies. The agent recognises this when the glossary definition of a currency field says it gives the currency of that amount. Adding such amounts across currencies does not give a meaningful total, so the agent:

1. uses the amount as it is when your question already groups or filters by currency;
2. otherwise uses a matching amount in one stated currency, such as an amount converted to a base or reporting currency, when the model has one;
3. otherwise uses the original amount, and the answer tells you the figure adds different currencies, shows it without a currency symbol, and suggests breaking it down by the currency field.

To get figures you can compare, ask for the amount by currency, or ask your model administrator to add an amount converted to one currency.

## Reading time ranges and comparisons

A row grouped by year can add up many days. The year label is not the date range. Check the filters in the answer's trace to see which days were included.

When you ask for category totals and a comparison with their average, the totals stay visible. The comparison uses the complete set of totals. If the result is incomplete, the answer explains that it cannot establish the comparison from those rows.

If you ask for a fixed baseline divided by each category total, the answer keeps
that ratio. If you ask how many average-sized rows make up a total, it keeps
that meaning too. Tessallite only replaces an unsafe average-across-categories
plan when both sides cover the same dates, filters, and people or records. If
they do not match, it refuses the substitution instead of answering a different
question.

## When to switch to Model Builder

Use Agent Chat for exploration and explanation. Switch to Model Builder when the answer reveals missing semantics: a measure needs a clearer definition, a dimension alias is confusing, a glossary term is missing, an aggregate is needed, or a row-security/persona rule blocks the intended audience.

## Related

See the [supported-function reference](../modelling/function-reference.md) for complete lists, worked examples and the rules for each expression type.
The [channel comparison](../modelling/function-reference.md#function-support-by-channel) shows which text, date and logical functions the Agent can call directly and when to ask for a published model field instead.

- [Configure your project agent](configure-agent.md)
- [Query shapes](query-shapes.md)
- [Questions Across Fact Groups](../querying/questions-across-fact-groups.md)
- [Model personas in Agent Chat](project-personas.md)
- [Agent log screen](agent-log-screen.md)
- [Write a judge rubric](write-a-judge-rubric.md)

---

← [Model Details](../modelling/model-details.md) | [Home](../index.md) | [Configure your project agent →](configure-agent.md)
