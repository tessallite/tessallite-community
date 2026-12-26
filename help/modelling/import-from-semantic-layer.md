---
title: "Import from a Semantic Layer Tool"
audience: modeller
area: modelling
updated: 2026-05-21
---

## What this covers

Tessallite can import semantic model definitions from three external platforms: **dbt** (MetricFlow v1.7+), **AtScale** (SML), and **Cube.dev**. The importer reads your existing YAML definitions and produces a Tessallite model with dimensions, measures, hierarchies, and a default persona. This article covers what each importer supports, what gets converted, and what needs manual setup after import.

---

## Supported formats

| Platform | Input format | Key construct |
|---|---|---|
| dbt MetricFlow | YAML with `semantic_models:` and `metrics:` keys | Semantic models, metrics, saved queries |
| AtScale SML | Multi-file YAML project (models, datasets, dimensions, metrics, calculations) | SML object types with `object_type:` key |
| Cube.dev | YAML with `cubes:` key | Cubes with measures, dimensions, joins |

---

## What gets imported

All three importers produce the same Tessallite bundle format. The table below shows what transfers and what needs manual attention.

| Concept | dbt | AtScale | Cube.dev |
|---|---|---|---|
| Tables | From `model` ref | From datasets | From `sql_table` |
| Columns | From measure/dimension `expr` | From dataset columns; calculated columns become user-defined attributes | From measure/dimension `sql` |
| Measures | Sum, count, distinct count, average, min, max and median | Sum, count, distinct count, average, min, max and median | Count, distinct count, sum, average, min and max |
| Dimensions | categorical and time | standard, time, degenerate | string, number, time, boolean, geo |
| Hierarchies | Auto-generated from time dimensions | From dimension hierarchy/level definitions | Explicit + auto-generated from time dimensions |
| Joins | Foreign entities reported for manual setup | From model relationships with single-column keys | Cross-cube joins skipped with a warning per join |
| Format strings | Not available | Supported patterns become Tessallite formats; unmatched formats produce a warning | Supported patterns become Tessallite formats; unmatched formats produce a warning |
| Display folders | Not available | Model metric folders take precedence over individual metric folders. A dimension uses the folder shared by its hierarchies. Conflicting folders leave it unassigned and produce a warning. | Not available |
| Personas | Default "Everyone" created | Default "Everyone" created | Default "Everyone" created; private cubes skipped |

Cube imports also skip private dimensions and private measures. Each skipped private member is reported in the import warnings with its name and type; it is never silently omitted.

---

## What needs manual setup after import

dbt time dimensions import as year, quarter, month and day levels, down to the dimension's grain. A weekly dimension stops at month and produces a warning, because the standard calendar does not number weeks. For weeks, add a hierarchy with the ISO Week or Retail 4-4-5 calendar type.

Cube import skips cubes defined by custom SQL. Each skipped segment produces a warning naming the cube and segment. Recreate segments as named sets or persona filters and configure aggregates separately. Cubes inherit their parent’s table and members unless overridden. When a cube's inheritance chain has a missing parent or a cycle, the importer uses only that cube's own definitions. AtScale import skips datasets defined by SQL, MDX calculations, distinct-sum metrics, and joins or hierarchy levels with multi-column keys. The importer reports roles that need to be recreated as dimension aliases and hidden metrics that were imported visible.

Each supported dbt simple metric with a `filter` or Cube measure with `filters` is imported as its own measure that keeps the aggregation and reads a [user-defined attribute](define-user-defined-attributes.md) `CASE WHEN <filter> THEN <value> END`. AtScale calculated columns are imported as user-defined attributes too. These attributes arrive unvalidated. After configuring the connection, sync the source columns for dbt and Cube, then validate the attributes. For Cube, the value and every filter must resolve on the cube’s own source table. A filtered count without a value expression counts matching rows. The report names skipped filtered measures, including unsupported aggregations, rolling or multi-stage calculations and expressions that cannot be represented.

Measures that the import report marks as disabled, such as a bare percentile from dbt or AtScale, an AtScale standard deviation or an unfiltered Cube running total or number measure, stay disabled when you recheck the model. Remove the disabled measure and recreate it with a supported definition before publishing.

If the Cube preview finds no importable models, it shows the warnings and disables Import.

Preview (dry run) applies every check of the import and then discards the result, so it refuses exactly what the import would refuse. Preview and import report the name each model receives; when the project already has a model of that name, the new one gets a numbered name such as `sales_2`. A file that is not UTF-8 text is refused with a message naming the file.

Review the warnings and compare the result with your source definitions. Common post-import tasks:

1. **Connections** -- The imported model has no database connections. Bind each table to a Tessallite connection pointing to your database.
2. **Joins** -- Review the relationships mapped from AtScale. Use the warnings to set up dbt foreign-entity joins and Cube cross-cube relationships manually where the models permit them.
3. **Calculated measures** -- dbt derived/ratio/cumulative metrics, AtScale MDX calculations, and Cube rolling_window/multi_stage measures all produce warnings; unfiltered Cube rolling_window and multi_stage measures are imported disabled. Create equivalent calculated measures or time variants in Tessallite.
4. **Row security** -- AtScale row_security objects produce a security warning. Configure personas and row-level security rules in Tessallite.
5. **Deploy** -- Save and deploy the model to make it available via XMLA and JDBC.

---

## How to import

### Via the API

```
POST /api/v1/projects/{project_id}/import/{format}
```

Where `{format}` is `dbt`, `atscale`, or `cube`. Send the YAML file (or a zip of the project directory for multi-file formats) as a file upload.

The response includes:
- `models_parsed` -- number of models found
- `warnings` -- items that need manual attention
- `bundle` -- the full Tessallite project bundle (JSON)

### Via the UI

1. Open your project in the Explorer.
2. Click **Import** next to **Add Model**.
3. Select the import format (dbt, AtScale, or Cube).
4. Upload your YAML file or project zip.
5. Review the parsed models and warnings.
6. Click **Import** to create the model.

---

## Tips

- **Multi-file projects**: dbt and Cube importers scan all `.yml` and `.yaml` files in a zip. AtScale imports expect the standard SML directory layout (models/, datasets/, dimensions/, metrics/, calculations/).
- **Private/hidden items**: Cube cubes, dimensions, and measures marked `public: false` are excluded from import. AtScale metrics with `is_hidden: true` are imported visible, with a warning naming each metric; hide them through persona allow-lists if needed.
- **Labels**: All three importers use label/title fields as display names when available, falling back to humanized versions of the slug.
- **Unsupported aggregations**: Check the import report and recreate the original calculation before using a measure that needs manual setup.

---

## Import from a data catalog

Besides YAML files, Tessallite can pull table and column metadata straight from a running **data catalog** — **DataHub**, **OpenMetadata**, or **Alation** — and build a starter model from it. Use this when your tables are already catalogued and you would rather not hand-write a model from scratch. This is a *live API* import, not a file upload: Tessallite calls the catalog's API at import time and reads what it returns.

**How it works.** You give Tessallite the catalog's API URL and an API token, and optionally a dataset filter to limit which tables come across. For a private catalog, the deployment operator must first list its exact API base URL in CATALOG_IMPORT_PRIVATE_URLS. Tessallite keeps the database and schema qualifiers supplied by OpenMetadata and the qualified table names supplied by other catalogs and assigns a unique alias when table names repeat. All columns start as dimensions. Dates and timestamps start as time dimensions. When you select a SQL Server connection, timestamp and rowversion columns are binary values and cannot serve as dates. The model is created **undeployed** and bound to a **placeholder connection** — you point it at the real source database and review the model before you deploy and query.

**To run it:**

1. Open the Model Builder and choose **Import**.
2. Pick **Data catalog (DataHub / OpenMetadata / Alation)** as the format.
3. Choose the **Catalog system**, then paste the **Catalog API URL** and an **API token**.
4. Optionally set a **Dataset filter** to import only datasets whose name matches a pattern. Leave it blank to import everything the catalog returns. One import reads at most 200 tables. If the catalog returns that many, the import warns that more tables may exist; narrow the filter and import the rest separately.
5. Optionally set a **Model name** of up to 255 characters, then run the import. Tessallite reports how many models, tables, measures, and dimensions it created, plus any warnings.

**What needs your attention afterwards:**

- Classify transaction tables as fact tables and define the measures you need before publishing.
- Configure the **real source connection** before you preview or deploy — the import uses a placeholder that cannot run queries.
- **Joins and hierarchies are not inferred** from the catalog. Add them by hand once the tables are in, the same as any other model.

**Tip:** give the API token a *read-only* catalog role. Tessallite only reads metadata; it never needs write access to your catalog.

---

## Related articles

- [Export and Import a Model](export-and-import-a-model.md)
- [Export and Import a Project](export-and-import-a-project.md)
- [Define Measures](define-measures.md)
- [Define Dimensions](define-dimensions.md)

---

<- [Import from dbt](import-from-dbt.md) | [Home](../index.md) | [Model Templates ->](model-templates.md)
