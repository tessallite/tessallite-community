---
title: "Model Personas in Agent Chat"
audience: tenant-admin
area: agent
updated: 2026-10-09
---

## Model persona authority

Agent Chat uses model personas defined by model-service. Model-service owns
personas, column security, matching, binding and model safety checks. Chat hosts
send identities and honor its returned scope or denial.

## Selected model and composite measures

Ordinary questions stay pinned to the selected model. A composite measure
reads its operand models, each under that model's own persona and security.
Selecting a persona for one model does not select it for another.

## Fact groups belong to the current turn

The web Agent pairs a Fact group choice with the selected model's persona when several groups exist. Composite operand models retain independent persona/group choices. Automatic retains existing caller access and supported model selection; a missing group or failed metadata blocks use rather than widening the turn.

Conversation **model_personas** remains the persisted persona authority. Fact-group choices are optional current-message/turn context, not new conversation grants. Send, create and retry must match the current persona write barrier; grounding, describe, query, KPI, named-object and result-reuse checks receive that same context.

An answer already in the conversation remains historical evidence of its original execution. Changing group does not recalculate or relabel it. A fresh access/reuse decision must qualify the requested current context; a response from an older in-flight turn is not delivered as the new context's answer.

---

## Existing conversations

An unavailable or denied persona blocks further use; it does not become
unrestricted access. Conversations with a legacy project-persona restriction
require a new conversation. The project-persona API is retired.

## Related

- [Agent Chat](agent-chat.md)
- [Configure your project agent](configure-agent.md)
- [Configure model-level personas](../modelling/configure-personas.md)
- [Column-Level Security](../modelling/column-level-security.md)

---

← [Configure your project agent](configure-agent.md) | [Home](../index.md) | [Author the glossary alias map →](glossary-alias-map.md)
