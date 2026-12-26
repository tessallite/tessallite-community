---
title: "Configure your project agent"
audience: tenant-admin
area: agent
updated: 2026-12-22
---

## What this covers

Every Tessallite project can carry an embedded conversational agent. The agent answers questions in natural language by translating them into queries against the project's published models. This article explains what the agent is, when it is the right tool, and how to configure it without weakening the project's safety, brand, and observability posture.


---

## What the agent is, and what it is not

The agent is a thin orchestration layer sitting on top of two LLM calls and the existing semantic engine. The first LLM (the *answer model*) reads the project policy plus the user's question, then emits a structured tool call: either a query plan, a clarification, or a refusal. The semantic engine validates and executes the query plan against the allow-listed models. A narration step turns the rows into prose. A second LLM (the *judge*) scores the final answer against a rubric.

The agent is **not** a free-form chatbot. It cannot invent measures, query unpublished models, return rows that violate row-level security, or act outside the project policy. Every answer is grounded in a deterministic query — the LLM chooses *what* to ask, the engine controls *how* the data is returned.

---

## When to enable the agent — and when not to

Enable it when:

- The project's models are well-modelled, with crisp measure and dimension names, and at least one published target so the engine can route queries.
- A defined audience (tenant users, embedded API callers, or both) needs natural-language access without writing JDBC clients.
- You can dedicate a few hours to writing the project brief, the glossary, and the judge rubric. The agent's quality is bounded by these three artefacts.

Hold off when:

- The model is mid-migration. The agent will hallucinate plausible answers from a half-published catalogue and erode user trust.
- You cannot articulate which questions are in-scope. An agent without a sharp scope refuses too often or answers too widely.
- You want a generative writing assistant. That is not what this is — the agent only narrates verified data.

---

## Where the settings are

1. Find the project in the list on the left and click the gear beside its name (**Project settings**).
2. In the panel that opens, look for the group **Conversational Agent**. It has six sections: **Setup**, **Identity & Tone**, **Knowledge**, **Guardrails**, **Query shapes** and **Advanced**.

A modeller can change these six sections. The AI provider that the agent uses is chosen in the section **LLM** of the group **Project**, which only a tenant administrator sees.

Each section has a **Save** button, and it saves what you changed in all the sections of the agent. The list of models in **Setup** has its own button, **Save allow-list**. **Knowledge** saves each model's notes in the window where you edit them.

### LLM: which AI does the work

A tenant administrator does this once for the project.

- **Providers.** The AI services this project may use. Add one with its key, then test it. Vertex AI needs a Google Cloud project ID and a location. Google does not accept custom base URLs. With DeepSeek, choose a model that thinks before it answers, such as `deepseek-flash`. The older name `deepseek-chat` answers at once, and it is less exact on questions about single records, such as the highest payment. You can enter a key for the project, or choose the operator's key; the operator's key shares one budget between projects.
- **Conversational agent.** The provider that answers the questions. If you remove it, the chat stops until you choose another one.
- **LLM judge.** The provider that checks the answers. If you choose none, the judge uses the same provider as the agent.

After an import, a message may say that the choice of the operator's key was cleared. Then enter a project key or choose the operator's key again.

### Setup

![Section Setup with the switch, the names and the list of models.](../assets/screencaps/agent-models.png)

- **The switch at the top.** It turns the agent on or off. It is off at first. To turn it on, the project needs an AI provider for the agent and at least one model in the list below.
- **Agent log screen.** Shows or hides the screen where you can read what the agent was asked and how it answered.
- **Display name.** The name above the chat. Use a name your readers know, such as *Acme Insights*.
- **Agent role.** A job title, such as *data analyst* or *controller*. It changes the style of the answers.
- **Locale.** The language form of the answers, for example `en-GB`.
- **Models.** Tick each model the agent may use, then click **Save allow-list**. A model that is not published cannot answer questions; the list tells you so.
- **Primary model.** The model the agent uses when the reader does not choose one. With **No primary**, the reader picks a model every time.

### Identity & Tone

- **Project brief.** Two to four sentences about your business: what you do, who asks the questions, and which numbers matter. The agent reads it for every question.
- **Query guidance.** Tells the agent how to look for data, for example "filter whole months on the year and month fields, not on the raw date". It never changes the wording of an answer. The safety policy is stronger than this guidance.
- **Tone preset.** *Professional* or *Friendly*.
- **Tone overrides.** Small additions, for example "use British spelling".
- **Brand guidelines.** A line that starts with `banned:` removes that phrase from every answer. A line that starts with `voice:` adds a short note at the end of the answer. The agent reads all other lines as advice.
- **Disclosure text.** A sentence added to every answer, for example "Figures are not audited".

### Knowledge

- **Per-model context.** For each allow-listed model, an *Edit context* button opens the per-model context dialog (model overview, analytical capabilities, abbreviation rules, example questions, derived aliases). The derived part (the model's calendar columns and dimension aliases) is worked out automatically the moment a model is added to the allow-list, again after each publish, and once more on the next question if it is ever missing. You do not need to open the dialog for the agent to know what the model offers; open it only to add hand-written guidance. The agent also reads the description written on the model itself and the description of each measure, dimension and user-defined attribute, so text kept up to date in Model Builder reaches the agent after the next deploy. A person whose persona hides part of the model does not get the free-text parts (model description, overview, capabilities, abbreviation rules, example questions), because free text can mention a hidden field.

### Guardrails

![Section Guardrails with the safety policy and the judge.](../assets/screencaps/agent-config.png)

- **Safety policy.** The topics the agent must refuse, one on each line, for example "salaries". The agent reads these lines before it looks for data. If a question is about one of them, it refuses and runs no query. Use clear, narrow topics: a word such as "sales" would stop honest questions. Do not use this list to hide data. Personas, column security and row security decide what each person may see, and values of tagged fields are never sent to the AI.
- **Content rules.** Advice on how to word an answer, for example "always show the currency". It never changes the query; for that, use *Query guidance*.
- **Judge mode.** The judge is a second check of each answer.
  - *Validated-first* is the normal choice. The reader sees the answer only after the judge has checked it.
  - *Async* shows the answer at once and checks it afterwards. It is faster, but a reader may see an answer that the judge later marks as wrong.
  - *Off* does not check answers. All other protections still work. You accept the risk.
- **Judge rubric.** The list of rules the judge uses. Click **Manage rubrics** to write one. See [Write a judge rubric](write-a-judge-rubric.md).
- **Block visibility.** What the reader sees when the judge stops an answer. *Transparent* shows the reason. *Opaque* shows only a general message, which is better for people outside your company.

### Query shapes

A shape is a form of question the agent knows, such as "one number" or "a list by category", and how the answer is shown. See [Query shapes](query-shapes.md).

### Advanced

**User-facing visibility** has four switches: *Show thought process*, *Show semantic query*, *Show physical query* and *Allow up/down feedback*. They decide how much of the agent's work the reader can see. If you hide the semantic query, the plan is hidden too. Without feedback, readers cannot vote or comment.

The other parts of **Advanced** are described below: budget, charts, webhook and retention.

### Budget and limits

Set any limit to zero to disable that limit.

Daily token budget counts input and output tokens. Daily cost budget (USD) uses the estimated charges recorded for the project. Both reset at midnight UTC. The usage shown includes active reservations for work in progress. When either limit is reached, the agent refuses new work until budget becomes available.

Max query complexity limits a single query. Each measure, dimension, filter comparison, sort entry, computed projection, outer alias and result filter adds to the count. A query above the limit is refused. Ask for fewer fields or simplify the filters.

### Output & Charts

- **Answer format.** Controls whether the narration is plain prose or a structured format. Plain prose is safest for most business users.
- **Include data table.** Shows the shaped result rows in a separate expandable table under the chart. Keep this on when users need to inspect values behind a visual.
- **Chart type selector.** Lets the agent choose a chart automatically, follow the LLM's chart hint, force a chart type, or disable charts.
- **Chart renderer.** Defaults to **Polished ECharts**. This renders backend-shaped visual artifacts with the Tessallite chart skin in both Agent Chat and the standalone conversational client. **Basic HTML** is the legacy static renderer for deployments that need sandboxed HTML output. It plots only returned numbers: a value returned as text, such as `0042`, keeps its spelling and is not drawn as a bar, point or slice; a pie that would have to leave such a value out shows the result table instead.
- **Chart size and palette.** Choose the chart size and colour set for new answers in web, standalone, embedded and Excel chat. Default uses Tessallite colours. Muted, high contrast and colour-blind safe are also available.

### Webhook

A webhook lets another system react the moment something happens in the agent — for example, posting every answer into a support ticket, or raising an alert whenever the judge blocks a reply. Tessallite sends a small JSON message to a web address you choose.

- **Webhook URL.** The HTTPS address that receives the messages. Only tenant and system administrators can see the saved address. An administrator can clear it to turn off the webhook. When the address is hidden, modellers can still rotate the signing secret and manage undelivered events. Saving a blank address as a modeller keeps the existing address. Only `https://` addresses are accepted, and addresses on your internal network are refused — a webhook that could reach an internal machine is a common way for attackers to get inside a network.
- **Signing secret.** Created automatically the first time you save a webhook URL. Every message Tessallite sends carries a signature made with this secret, so the receiving system can prove the message really came from you and was not faked by someone else who guessed your address.
  - Press **Rotate signing secret** to replace it — for example if the old one may have been seen by the wrong person, or when someone with access leaves.
  - The new secret is shown **once**, immediately after you rotate. Copy it straight into the receiving system. Tessallite never shows it again, because storing a readable copy of a secret is exactly what makes secrets leak.
  - Rotation takes effect at once. The very next message is signed with the new secret, so update the receiver promptly or it will start rejecting messages.
  - **Changing the webhook URL also replaces the secret, automatically.** Think of the secret as a key you cut for one particular door. If you point the webhook at a different address, the people at the old address would still be holding a key that opens the new door — so Tessallite cuts a new key and shows an inline notice after you save. Press **Rotate signing secret** to read the new value and give it to the new receiver. Until you do, messages are signed with a key the new receiver does not have, so it will turn them away and they will appear in the **Undelivered events** list with its own error message. Changing anything else on this page — the display name, the tone, which events you want — never touches the secret.
- **Events sent.** Tick which events you want. **All events** is the default and also covers any new event type added in a future release, so you never miss something new. Untick it to choose individually:
  - *Conversation started* — someone opened a new chat.
  - *Answer delivered* — the agent answered a question.
  - *Question refused* — the agent declined to answer (for example, the question broke a guardrail).
  - *Answer blocked by the judge* — an answer failed its quality check and was withheld.
  - *Feedback submitted* — a user gave an answer a thumbs up or down.

  You must select at least one event. A tenant or system administrator can clear the webhook URL to stop delivery.
- **Undelivered events.** If the receiving system is down or rejects a message, the event is added to this list straight away and Tessallite retries it a few times in the background. A retry that gets through removes it from the list by itself. If Tessallite's own database is briefly unavailable, the event is added as soon as the database is back, and no retry is made until it is; a later failed retry is likewise recorded once the database is back, so the list always shows the latest attempt. Whenever that first save is known to have failed, the event stays recoverable in this way. In the rare case where the database lost its reply to an event's first save and no longer knows whether the save happened, the event is dropped and is not put in the undelivered list, because you may have discarded it meanwhile. The agent service then writes an error to its log naming the tenant, project, event id and event type (never the message content or the destination's secret), so your administrator can follow up. If the agent service restarts before the retries finish, the event stays in the list for you to retry, rather than being thrown away.
  - If the agent service is busy, a subscribed event can appear in Undelivered events with zero attempts and a busy-service message. The receiver has not been contacted. Delivery does not resume automatically when capacity returns. Choose Retry to send the event. If Retry returns HTTP 429, the entry remains available. Try again later or choose Discard to remove it permanently. If the service also runs out of space to recover database saves, it refuses new conversations, messages and feedback with HTTP 429 before saving them. Retry the original operation later.
  - **Retry** sends that event, using the address and secret you have configured *now*. Use it when the service or receiver is ready.
  - **Discard** deletes the event permanently. Use it for events you no longer care about. A discarded event never comes back.
  - The **Destination** column shows only the address's host (for example `https://hooks.example.com`), never the full address. Web addresses often carry a token in the path or after the `?`, and this list is something people screenshot and paste into tickets.

> **Tip.** Before you rely on a webhook, point it at a free request-inspection service and send yourself a test question. You will see the exact message shape, and you can confirm the signature header arrives.

> **Common mistake.** Rotating the secret and then forgetting to update the receiver. The receiver keeps checking signatures against the old secret, rejects everything, and each rejected message lands in *Undelivered events*. If that list suddenly fills up right after a rotation, that is almost always why.

### Retention

- **Conversation retention (days).** Set how many days an unpinned conversation can be inactive before automatic cleanup. Pinned conversations are kept until you unpin or delete them.

---

## A worked example: turn on the agent for a project

You use a project named **Project 1**. You are signed in as a tenant administrator.

1. Click the gear beside **Project 1**.
2. Open **LLM**. If there is no provider under **Providers**, add one and test it. Under **Function assignments**, choose it for **Conversational agent**, then save.
3. Open **Setup**. Under **Models**, tick `modelx` and `modely`, then click **Save allow-list**.
4. In **Display name**, type `Acme Insights`.
5. Open **Identity & Tone**. Write a short project brief, for example "Acme is an online shop. Managers ask about payments and fees by country and month."
6. Open **Guardrails**. In **Safety policy**, type "individual employee salaries". Choose a judge rubric and leave the judge mode on *Validated-first*.
7. Go back to **Setup**, turn on the switch at the top, and click **Save**.
8. Close the panel. On the page of the project, click **Start conversation** and ask "What were sales last month?". The answer shows the number, where it came from, and the result of the judge.

If the judge marks a good answer as wrong, improve the rubric. See [Write a judge rubric](write-a-judge-rubric.md).

---

## Common pitfalls

- **Empty allow-list.** The agent will refuse every question with "no allow-listed models". Tick at least one model.
- **Project brief stuffed with model details.** The brief is read on every turn. Keep it short; put per-model context in the glossary alias map. See [Author the glossary alias map](glossary-alias-map.md).
- **Safety-policy lines that name common words.** "Sales" as a forbidden topic can cause the planner to refuse legitimate sales questions. Use specific multi-word phrases.
- **Sync judge with a slow LLM.** Sync mode adds the judge latency to the user-visible response time. If you must run sync, pick a fast small judge model (e.g., a 7B class model on the same provider).
- **Brand guidelines treated as prose.** The `banned:` and `voice:` keywords are *significant* — only those are mechanically enforced. Other lines are advisory.

---

## Operating the agent

Once enabled, the agent earns its keep through three feedback loops:

- **Per-turn user feedback.** Up/down votes land on the turn record. Track the up/down ratio in *Metrics*.
- **Judge calibration.** The judge runs on every OK turn and produces a verdict. Review the *Recent calibration* table weekly: if pass-rate is below 70 %, the rubric or the model context needs work.
- **Eval runs.** *Metrics → Run eval* fires the agent against every example question registered in the per-model contexts. Use this after every meaningful change to the brief, the glossary, or the rubric to catch regressions before users see them.

---

## Related reading

- [Author the glossary alias map](glossary-alias-map.md)
- [Write a judge rubric](write-a-judge-rubric.md)
- [Composite Measures](../modelling/composite-measures.md)
- [Query shapes](query-shapes.md)

---

← [Agent Chat](agent-chat.md) | [Home](../index.md) | [Model Personas in Agent Chat →](project-personas.md)
