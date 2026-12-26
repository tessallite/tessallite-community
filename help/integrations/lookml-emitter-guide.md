---
title: "LookML Emitter"
audience: modeller
area: Integrations
updated: 2026-12-12
---

## What this covers

Tessallite generates a Git-backed LookML adapter project from a deployed
semantic model for testing in a separate Looker instance. Data Studio direct
connections use their own JDBC setup.

## Generate the project

In the web application, open **Export** and select **LookML (.zip)**. Choose a
deployed model, enter the connection name configured in the target Looker
instance, and download the generated project.

The same download is available through the authenticated API:

```text
POST /api/v1/projects/{project_id}/models/{model_id}/export/lookml
{"connection": "tessallite_gateway"}
```

For offline generation and drift checking, save the model's deployed version
and run the CLI on it. LookML always describes the deployed version, which is
what Looker queries through the gateway, never unsaved or undeployed edits.
Either file works:

- the deployed version, read with
  `GET /api/v1/projects/{project_id}/models/{model_id}/versions/{deployed_version_id}`
  (pass the project id as `--project`);
- an export of the whole project (pass its id or slug as `--project`).

```bash
tessallite/scripts/tessallite-lookml-export \
  --snapshot-file deployed-version.json \
  --project <project-id> \
  --model <model-id-or-slug> \
  --out generated/lookml \
  --connection tessallite_gateway
```

The CLI refuses the single-model export file (`GET .../snapshot-export`),
because it holds the draft. It also refuses a version that is not the deployed
one and a model that has never been deployed. Deploy the model first, then
save its deployed version.

Output contains:

- `views/<table>.view.lkml` for semantic tables.
- `models/<project>.model.lkml` with one explore per fact table and its
  declared joins.
- `manifest.lkml` containing model identity, deployed version, and drift hash.

Example: Sales and Returns are fact tables that both use Product. The project
has a `sales` explore and a `returns` explore, each joined to `product`.
Neither explore joins the other fact table, so sales are never repeated once
per return line. An explore joins only the tables in its fact's fact group:
if Product Detail is in the Returns group only, the `returns` explore joins it
through `product` and the `sales` explore does not, because Tessallite cannot
answer a sales measure by a Product Detail field.

## Run in a test environment

Generated views query testing-only adapter relations named
`public.<model_slug>__<table_alias>`. The gateway leaves them off by default
(`LOOKER_GATEWAY_ENABLED=false`). Enable `LOOKER_GATEWAY_ENABLED=true` only on
a test gateway and use a single dedicated account with privileged access. The
connection uses that account's access for every query, without per-user
persona narrowing.

Store the test account's password or token only in Looker's connection
settings. Never include it in the generated LookML project or the deployed
Tessallite package, including its release bundle and container images.

The adapter omits fields the modeller explicitly hid. Keys hidden
automatically for joins retain their hidden display setting in relationship
metadata. If a relationship uses an explicitly hidden key, generation stops
and names the relationship and key. If a dimension or measure uses an
explicitly hidden column, generation stops and names the field. Unhide the
required key or column before exporting. A viewer connecting to the same
gateway sees only the ordinary persona-scoped model relations.

## Check drift

Re-export after a model change and run the same command with `--check`. A
non-zero result means checked-in generated output no longer matches the
Tessallite model snapshot.

When a table leaves the model, its old view file stays in the output folder.
The command writes the new files, names each file that the model no longer
produces, and ends with a non-zero result. Delete the named files, or move
your own files out of the `models` and `views` folders.

## Contract and limits

The emitter produces published dimensions, standard physical measures,
declared single-column primary keys, joins, drills, and supported suggestion
hints. A count measure keeps its Tessallite meaning: it counts the rows where
its column is not empty, for example orders with an email address, not all
orders. The export includes a count measure only when it belongs to a fact
table. A count measure on any other table is left out and named in the
warnings, because Looker repeats that table's rows once per matching fact row
and would count them more than once.

Count and distinct count require a published dimension for the counted column.
If it is missing, the exporter skips the measure and names it in a warning.
The web download checks deployed measures against recorded source changes. The
offline command can only report invalidations recorded in its input file.

Some model items have no LookML equivalent. They are left out, the rest of the
model is exported, and `warnings.json` in the download (or the CLI's warning
lines) names each one:

- calculated, time-variant and semi-additive measures;
- a measure whose aggregation LookML cannot express, such as a median;
- an invalid dimension or measure, for example one whose source column was
  removed;
- dimensions backed by an expression;
- a direct link between two fact tables, because one explore cannot keep each
  fact's grain;
- a join to a table outside the explore's fact group, because that group
  cannot answer the table's fields.

It intentionally does not generate persistent derived tables, arbitrary
Liquid/parameter SQL, or composite primary keys. Hand edits to generated files
are outside the generated contract; regenerate and review them as owned drift.

## Related

- [Optional Looker-hosted workflow](looker-studio-via-looker-guide.md)
- [Looker Studio Direct Connection](looker-studio-connection-guide.md)

---

<- [Looker Cloud Core - Not Required](looker-cloud-core-connection-guide.md) | [Home](../index.md) | [Excel XMLA Connection Guide ->](excel-xmla-connection-guide.md)
