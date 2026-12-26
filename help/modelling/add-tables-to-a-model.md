---
title: "Add Tables to a Model"
audience: modeller
area: modelling
updated: 2026-12-22
---

![Sources & Targets panel with a source and its Add Tables button.](../assets/screencaps/model-builder-add-table.png)

## What this covers

A model starts empty. Before you can build a measure such as *Total sales*, the model must know which tables hold the data. This page shows how to choose the tables and how to tell Tessallite what kind of table each one is.

---

## Before you start

- The project needs a working connection. See [Create a Project](create-a-project.md) and [Add a Data Source](add-a-data-source.md).
- You must be a modeller or a tenant administrator.

---

## Steps

1. Open the model.
2. In the toolbar, open the group **Data Sources** and choose **Sources & Targets**.
3. Click the source that holds your tables, so that it opens.
4. Click **Add Tables**.
5. If the source is large, type a schema name in **Schema filter**, or the name of one table in **Exact table name**. Then click **Scan**. A schema is a folder of tables inside the database.
6. Tick the tables you need, or tick **Select all**.
7. Click **Auto-Classify**. The button shows how many tables you ticked. Tessallite looks at the data and suggests a type for each table and a role for each column.
8. Check the suggestions under **Auto-Classification Results** and correct what is wrong. Then click **Confirm and Add**.

The tables now appear on the canvas as cards.

> You can click **Add Without Classify** instead. This is quicker, and it does not read your data. Every table then starts as *Dim (Detail)*, and you set the types yourself.

---

## Which type is right?

Ask one question about the table: does each row record something that **happened**, or does it **describe** something?

- A sale happened. The table of sales is a **fact** table.
- A shop is described by its name and its city. The table of shops is a **dimension** table.

| Type | Use it for | Example | Used in prepared summaries? |
|---|---|---|---|
| **Fact** | Events that you count or add up. | Sales, payments, page visits | Yes |
| **Dimension (aggregate)** | Descriptions you often group by. | Shops, products, dates | Yes |
| **Dim (Detail)** | Descriptions you only look up or filter on. | Customer addresses | No |

A *prepared summary* is a small table of ready answers, such as sales per shop per day. Tessallite reads it instead of the full table, so reports open faster.

A measure must read from a fact table, so a model needs at least one. It may have several, for example *Sales* and *Returns*. Then each one must belong to a [fact group](fact-groups-and-drill-across.md).

You can change a type later. Click the **Edit** pencil beside the table in **Sources & Targets**.

---

## What the check of your data costs

Auto-classification reads the tables that you ticked. It counts the rows and compares the values in the columns. On a large table this can take time, and a cloud database may charge for the read. Tick only the tables you need.

BigQuery and Spark estimate the number of different values. The other databases count them exactly.

---

## When the list is not complete

A very large database can hold more tables than one list can show. A message then tells you that more tables are available. Type the schema and the exact table name, then click **Scan** to find the table you need.

---

## Joining the tables

A new table stands alone on the canvas until you join it to another table. **Model Health** lists every table that is not joined. See [Define Joins](define-joins.md).

Click the title of a card to find the same table in **Sources & Targets**.

---

## Removing a table

1. In **Sources & Targets**, open the source and find the table.
2. Click the bin (**Delete table**) and confirm.

This removes the table from the model only. The table in your database stays as it is. Joins, dimensions, measures and summaries that use the table are removed with it or stop working, so look at **Model Health** afterwards. Tessallite refuses the removal while a security rule needs the table; change that rule first.

---

## Related

- [Sources, Tables, and Joins](../concepts/sources-tables-and-joins.md)
- [Define Joins](define-joins.md)
- [Create a Project](create-a-project.md)

---

← [Add a Data Source](add-a-data-source.md) | [Home](../index.md) | [Source Statistics →](source-statistics.md)
