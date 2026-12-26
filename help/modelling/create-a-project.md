---
title: "Create a Project"
audience: modeller
area: modelling
updated: 2026-12-22
---

![New project window with the identifier and the display name.](../assets/screencaps/create-project-dialog.png)

## What this covers

A project is a named place that keeps related work together: the connections to your data, the models built on that data, and the list of people who may use them. This page shows how to create one.

Think of a project as a folder for one subject. A shop might have a project **Sales** and a project **Stock**. The people who work on sales see the sales models and do not have to look past the stock ones.

---

## Before you start

- You must be a **tenant administrator**. A modeller can work in a project but cannot create one.
- You do not need the details of your database yet. You add the connection after the project exists.

---

## Steps

1. Sign in. The list of projects is on the left, under **Projects**.
2. Click the plus button beside **Projects** (**Create project**). The **New project** window opens.
3. Type a short identifier, for example `sales`. It becomes part of web addresses, so it may hold only lowercase letters, digits, hyphens and underscores. Two underscores in a row are refused, because Excel and Power BI use them to separate the workspace, project and model names.
4. Type a **Display name**, for example `Sales`. This is the name people see. If you leave it empty, the identifier is shown instead.
5. Click **Create**. The project appears in the list on the left.

> A new project is empty. Creating it does not connect to any data and does not cost anything.

---

## What to do next

1. **Connect your data.** Click the gear beside the project (**Project settings**), open **Connections**, and add the database that holds your data. See [Manage Connections](manage-connections.md).
2. **Create a model.** Click the plus button beside the project (**New model**).
3. **Add tables.** Open the model and choose the tables it uses. See [Add Tables to a Model](add-tables-to-a-model.md).

A project can hold many models and many connections. You do not need a new project for each database or each model. Create a new project when a different group of people should have access, or when the subject is different.

---

## Changing a project later

These buttons stand beside the project in the list on the left:

| Button | What it does |
|---|---|
| **Project settings** (gear) | Opens the connections, the settings and the access list of the project. See [Project Settings](../admin/project-settings.md). |
| **Rename project** (pencil) | Changes the display name. |
| **Delete project** (bin) | Permanently removes the project with all its models and connections. Your source data is not touched. |

---

## Related

- [Projects and Models](../concepts/projects-and-models.md)
- [Add a Data Source](add-a-data-source.md)
- [Workspaces and Tenants](../concepts/workspaces-and-tenants.md)

---

← [KPIs](../concepts/kpis.md) | [Home](../index.md) | [Manage Connections →](manage-connections.md)
