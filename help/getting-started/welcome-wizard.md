---
title: "Welcome Wizard"
audience: all
area: getting-started
updated: 2026-12-21
---

## What this covers

![Live Welcome route as rendered in the deployed acme-demo application.](../assets/screencaps/welcome-wizard-live.png)

The welcome wizard is a guided first-time setup flow that walks new users through the core steps of using Tessallite: connecting a data source, building a model, running a query, and connecting a BI tool. This article explains what each step covers, when to skip, and how to relaunch the wizard later.

---

## When it appears

Tenant administrators see the tour on first sign-in. After completing or skipping it, it does not appear again on login. You can relaunch it at any time from the user menu.

---

## The five steps

### 1. Welcome

An overview of Tessallite's core concepts: projects, models, connections, measures, and dimensions. Provides context for the steps that follow.

### 2. Add Sources

Open Explorer in a new tab and choose or create a project and model. Sources opens in Model Builder. If needed, set up a connection in Connections first. Add a table and return to the tour tab.

### 3. Build Model

Choose the same model to open Measures. Define a measure, then open Dimensions to add a grouping field.

Queries use only the deployed version of a model, so publish your changes before you query them: click **Save** in the model toolbar to keep your edits as a version, then click **Deploy** to publish that saved version. If you cannot deploy, ask a modeller of the project to deploy your changes.

### 4. Run Query

Choose a model to open Measure Query. Select a measure, add a dimension to **Rows** and click **Run**. Measure Query reads the deployed version of the model: fields added or changed since the last deploy appear only after the model is saved and deployed.

### 5. Connect BI Tool

Choose your model to open Endpoints. Copy the configured JDBC or XMLA details for your BI tool.

---

## Skipping steps

Each step before the last has a **Skip** button that advances to the next step without performing any action. There is also a **Skip All** link that completes the wizard immediately.

**When it is OK to skip:**
- Experienced users who already understand the platform and want to get started immediately.
- Users who have already set up their environment and just need to clear the first-login prompt.

**When skipping may cause confusion:**
- First-time users who skip and then don't know where to find the data source dialog or model builder. The wizard provides context for navigating the platform — skipping loses that context.

---

## Relaunching the wizard

To relaunch the wizard after it has been completed:

1. Click the **user icon** in the top-right corner of the app bar.
2. Select **Welcome Tour** from the dropdown menu.
3. The wizard opens. Navigate through the steps again as needed.

Relaunching does not reset your onboarding status — it simply shows the wizard again for reference.

---

## Related

- [What is Tessallite](what-is-tessallite.md)
- [First-Time Setup](first-time-setup.md)
- [Connect a BI Tool](connect-a-bi-tool.md)
- [Demo Tenant: acme-demo](acme-demo-tenant.md)

---

← [First-Time Setup](first-time-setup.md) | [Home](../index.md) | [Workspace Explorer →](workspace-explorer.md)
