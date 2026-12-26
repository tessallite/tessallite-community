---
title: "Import from dbt"
audience: modeller
area: Modelling
updated: 2026-05-22
---

## What this covers

If your team already defines metrics in dbt, you can bootstrap a Tessallite model from a dbt project instead of building it by hand. The importer reads dbt's `semantic_models` and `metrics` and maps them onto Tessallite tables, dimensions, and measures, giving you a working model to review, connect, and deploy.

---

## What gets imported

| dbt concept | Tessallite equivalent |
|---|---|
| `semantic_model` | A model table (the entity it is defined on becomes the source table) |
| `entity` (primary / foreign) | Join keys used to relate tables |
| `dimension` (categorical) | A dimension |
| `dimension` (time, with grain) | A time dimension with its grain |
| `measure` | A measure with its aggregation (sum, count, average, and so on) |
| `metric` (simple) | The measure it names (label and description); with a `filter`, a new measure over a user-defined attribute `CASE WHEN <filter> THEN <value> END` that keeps the aggregation |
| `metric` (ratio / derived / cumulative) | Imported with a warning for manual review |

---

## Run the import

Provide the dbt definitions either as a single `schema.yml` (or the project's `semantic_models` YAML) or as a zip of the dbt project. The importer accepts dbt v1.7 and later.

**From the API:**

```bash
curl -X POST http://localhost:3000/api/v1/projects/<project_id>/import/dbt \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@my_dbt_project.zip"
```

The response reports the models created, under the names they received, and lists any metrics that need manual follow-up. Add `?dry_run=true` to preview: the preview applies every check of the import and keeps nothing.

---

## After importing

1. **Bind a connection.** The imported model references table and column names from dbt but has no live credentials. Attach a data source so Tessallite can read the underlying tables — see [Manage Connections](manage-connections.md).
2. **Review classifications.** Confirm the fact and dimension tables, join keys, and measure aggregations are what you expect. Adjust on the canvas as needed.
3. **Resolve metric warnings.** Sync the table's source columns and validate the user-defined attributes that carry metric filters. The report names any metric whose filter or value expression cannot be represented. Ratio, derived, and cumulative metrics are imported as a best effort; rebuild them as [Calculated Measures](calculated-measures.md) or [time variants](configure-time-variants.md) where the warning asks you to.
4. **Save and deploy.** Once the model validates, save a version and deploy it so BI tools and the agent can query it — see [Deploy a Model](deploy-a-model.md).

---

See [Known limitations: dbt import](../concepts/known-limitations.md#dbt-import) for the current constraints.

---

## Related

- [Create a Project](create-a-project.md)
- [Add a Data Source](add-a-data-source.md)
- [Calculated Measures](calculated-measures.md)
- [Export and Import a Model](export-and-import-a-model.md)

---

← [Metadata Authority, Git and Imports](metadata-authority-git-and-imports.md) | [Home](../index.md) | [Import from a Semantic Layer Tool →](import-from-semantic-layer.md)
