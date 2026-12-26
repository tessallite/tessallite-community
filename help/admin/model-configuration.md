---
title: "Model Configuration"
audience: tenant-admin
area: Admin
updated: 2026-12-22
---

# Model Configuration

![Model settings with the tab Aggregates open.](../assets/screencaps/model-configuration-tab.png)

## What this covers

Every model works with sensible values from the start. This page shows how to change a value for one model only, without touching the other models.

---

## Opening the settings

1. Open the model.
2. In the bar at the top, choose **More**, then **Settings**.
3. Choose a tab.

---

## How a value is chosen

Under each setting you see **Inherits** and a value. This is the value the model uses while you leave the field empty.

Think of a school. The school has a rule: lunch is at twelve. One class may set its own time. That class follows its own time, and all the others still eat at twelve. If the class removes its own time, it eats at twelve again.

A model works in the same way. Tessallite looks for a value in this order and takes the first one it finds:

1. the model,
2. the project,
3. the whole system,
4. the value built into Tessallite.

To set a value for this model, type it and click **Save**. The word **overridden** then appears beside the setting. To go back, click **Clear**.

---

## Example: refresh the summaries later

Your data arrives at three in the morning. The summaries of this model are refreshed at two, so they always show the day before.

1. Open the **Aggregates** tab.
2. Find **Default aggregate schedule** and set it to four in the morning.
3. Click **Save**.

New summaries of this model that have no schedule of their own are now refreshed after the data has arrived. Other models keep their time.

---

## The tabs

| Tab | What you set there |
|---|---|
| **Preferences** | How the model builder looks to you, for example how lines between tables are drawn. |
| **LLM** | Which AI provider helps with this model. |
| **Aggregates** | When prepared summaries are refreshed, and how long unused ones are kept. |
| **AI Optimizer** | When Tessallite looks for new summaries that would help, how many it may create, and how sure it must be. |
| **Pocket** | Whether small ready-made result tables may be kept for this model, how many, and how large. |
| **Predictive** | How summaries that were made in advance are judged: for how long, and how often they must be used to stay. |
| **Limits** | How long a query may run and how many rows it may return. |
| **Regional** | The currency, time zone and country of this model. |
| **SLA** | By what time each day the data must be refreshed. See [Refresh SLA Declarations](scheduler-sla.md). |
| **Statistics** | What Tessallite knows about the size of your tables. |

People who may edit the model also see **Solidatus**, **Collibra** and **Metadata authority**. They connect the model to a data catalogue, which is a separate system that describes a company's data.

---

## Limits

A limit protects your database from a query that is far too large. Leave a field empty and the model has no limit of its own. The limit for the whole system still applies.

For example, the system allows a query to run for 120 seconds. One very large model needs more time, so you set its **Query timeout** to 300 seconds. The other models keep 120.

---

## Regional

Leave a field empty to use the value of the project.

- **Currency.** A three-letter code such as `USD`, `EUR` or `GBP`. Every measure with the currency format shows its sign, in the web app and in Excel. A model in euros shows `€1,234.50`. A model in Japanese yen shows `¥1,235`, because yen has no smaller coins. The stored number stays the same; only the way it is shown changes.
- **Time zone.** A name such as `GMT`, `Europe/London` or `America/New_York`.
- **Country.** A two-letter code such as `US`, `GB` or `DE`.

If a code is not valid, Tessallite refuses it and tells you what it expected. Excel shows a new currency after its next refresh.

---

## Common mistakes

- **Changing many things at once.** Change one value, watch the model for some days, then change the next. Otherwise you cannot tell which change helped.
- **Setting the same value on many models.** For the regional settings, set it once on the project and clear it on the models.
- **Two jobs at the same time.** If the summaries are refreshed at the same minute as the AI optimizer runs, both are slower. Leave some time between them.

---

## Related

- [Project settings](project-settings.md)
- [Manage aggregate schedules](../modelling/manage-aggregate-schedules.md)
- [Use the AI optimiser](../modelling/use-the-ai-optimiser.md)

---

← [Project Settings](project-settings.md) | [Home](../index.md) | [Audit Log →](audit-log.md)
