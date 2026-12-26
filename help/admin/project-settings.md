---
title: "Project Settings"
audience: tenant-admin
area: Admin
updated: 2026-12-22
---

# Project Settings

![Project settings panel with its sections on the left.](../assets/screencaps/project-settings-panel.png)

## What this covers

Project settings hold everything that the models of one project share: the connections to your data, the AI provider, the conversational agent, and the people who have access.

You set these things once. For example, you enter the password of your database one time, and every model in the project can use that connection.

---

## Opening the settings

1. Find the project in the list on the left.
2. Click the gear beside its name (**Project settings**). A panel opens on the right.
3. Choose a section from the list on the left side of the panel.

To see more at once, click **Expand panel** at the top of the panel. Click **Retract panel** to make it small again.

---

## The sections

What you see depends on your role. A tenant administrator sees all three groups. A modeller sees only the group **Conversational Agent**.

### Project

| Section | What you do there |
|---|---|
| **Connections** | Add, test and change the connections to your databases. |
| **LLM** | Add an AI provider, and choose which one does which job: answering questions, checking answers, suggesting summaries and writing the glossary. |
| **Branding** | Set the look that your users see. |
| **Calendar labels** | Choose how a financial year is written, for example `FY2026`. The change shows after the next rebuild of the calendar. |
| **Regional settings** | Set the usual currency, time zone and country. |

### Conversational Agent

The agent answers questions that people type in plain words.

| Section | What you do there |
|---|---|
| **Setup** | Turn the agent on or off, give it a name, and tick the models it may use. |
| **Identity & Tone** | Describe your business in a few sentences and choose how the agent speaks. |
| **Knowledge** | Add notes about a model that help the agent understand it. |
| **Guardrails** | List the topics the agent must refuse, and choose how its answers are checked. |
| **Query shapes** | Control which forms of question the agent may use. |
| **Advanced** | Set spending limits, how long conversations are kept, what users can see, charts, and messages to other systems. |

See [Configure the conversational agent](../agent/configure-agent.md).

### Administration

| Section | What you do there |
|---|---|
| **Users & Access** | Decide who may open the project and what they may do. |
| **Audit Log** | See who changed what, and when. |
| **Webhooks** | Send a message to another system when something happens. |
| **SSO Mappings** | Give a role to a group from your company sign-in. |
| **Identity provider** | Connect your company sign-in. |
| **Embed tokens** | Let another website show Tessallite content. |
| **Security Audit** | See the record of security events. |
| **Git Integration** | Keep a copy of published models in a Git repository. |

---

## Example: a currency for the whole project

Your company works in euros. You have five models, and each one shows money.

1. Open the project settings and choose **Regional settings**.
2. Type `EUR` in **Default currency**.
3. Save.

All five models now show the euro sign. You did not have to open any of them. The numbers themselves do not change; a currency is only a sign in front of the number.

One model holds amounts in pounds. Open that model, go to **Settings**, choose **Regional**, and type `GBP`. The model's own value wins over the project's value.

---

## Regional settings

| Setting | What to type | Used when it is empty |
|---|---|---|
| **Default currency** | A three-letter code: `USD`, `EUR`, `GBP` | `USD` |
| **Default time zone** | A time zone name: `GMT`, `Europe/London` | `GMT` |
| **Default country** | A two-letter code: `US`, `GB`, `DE`. It is a note only and changes no number or date. | `US` |

---

## Testing an AI provider

In the **LLM** section, the test button beside a saved provider tests it as it is saved.

While you edit a provider, **Test Connection** tests what you have typed, before you save it.

- **Keeping the key.** Leave the key empty to keep using the saved one. The saved key is never shown.
- **Changing the address or the provider.** The key field is cleared. This is on purpose: a key for one address must not be sent to another. Set the address first, then type the key for it.
- **Going back to the usual address.** Clear **Base URL**.
- **Vertex AI.** Enter a Project ID and a Location. Saving this choice removes any saved key.

---

## Saving

Your changes count only after you click **Save**. If you go to another section of the agent before saving, what you typed is kept until you close the panel. There is no undo button: to go back, type the old value and save again.

---

## Common mistakes

- **Adding the same AI provider twice.** One provider can both answer questions and check the answers. Add it once and choose it for both jobs.
- **Turning on the agent before testing the connection.** If the connection does not work, every question fails. Test it first.
- **Writing a long project description.** The agent reads it for every question. A few clear sentences work better than a page.

---

## Related

- [Configure the conversational agent](../agent/configure-agent.md)
- [Model configuration](model-configuration.md)
- [System Configuration](../system-admin/system-configuration.md)
- [Workspace Settings](workspace-settings.md)

---

← [Workspace Settings](workspace-settings.md) | [Home](../index.md) | [Model Configuration →](model-configuration.md)
