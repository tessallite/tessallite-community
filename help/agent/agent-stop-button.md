---
title: "Agent Stop Button"
audience: all
area: agent
updated: 2026-09-01
---

## What this covers

While the agent is streaming a response, the **Send** button transforms into a **Stop** button. Clicking it ends the live display and asks the service to stop that answer. This page explains when the button appears, what happens when you click it, and what limitations apply.

---

## When the Stop button appears

The Stop button replaces the Send button whenever a server-sent events (SSE) stream is active — that is, from the moment you send a message until the agent finishes its response. Once the response completes (or is cancelled), the button reverts to Send.

---

## What happens when you click Stop

1. Chat keeps the question and text already displayed and shows “Stopping this answer…” until the service confirms. If the service had not started the question yet, it records the question as stopped and never answers it. If the stop request cannot reach the service, chat says the stop is not confirmed yet and tries again while the chat is open, visible and online. It does not resend the question.
2. The service marks an unfinished turn as stopped. Reopening the conversation shows the stop notice. Partial text is local to the open chat.
3. If the answer was already saved, its review finishes and the saved result takes precedence. If the service cannot confirm Stop, chat warns you to check the result.
4. A reload or lost connection leaves the turn running. Chat checks the saved answer and pending review while the page is visible and online. If chat cannot yet confirm that the service received your question, it says so and keeps checking; Stop cancels the question for good.

---

See [Known limitations: Agent Stop button](../concepts/known-limitations.md#agent-stop-button) for the current constraints.

---

## Related

- [Agent Chat](agent-chat.md)
- [Agent Conversation Export](agent-export.md)
- [Configure your project agent](configure-agent.md)

---

<- [Agent Conversation Export](agent-export.md) | [Home](../index.md) | [Create a Workspace ->](../admin/create-a-workspace.md)
