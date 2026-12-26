# Collibra Integration

Status: active. Updated 2026-06-13.

## What it is

The Collibra integration builds a Collibra-shaped preview of your Tessallite semantic model — metrics, dimensions, KPIs, glossary terms, and downstream reports, with ownership, classifications, and relationships.

Preview and Dry Run compute the export payload locally. They do not contact Collibra or change its catalog.

Inactive connections refuse Test Connection and Dry Run. Enable the connection before using either action.

## Who it is for

- **Modellers** who want to inspect how their model maps to a governance catalog
- **Tenant Admins** who configure the connection to the Collibra instance
- **Data Stewards** who review ownership and classification mappings

## What the preview contains

When you preview or dry-run a model export, Tessallite maps these objects into Collibra-shaped assets with attributes, relations, and responsibilities:

| Tessallite object | Collibra asset type |
|---|---|
| Project | Data Domain |
| Model | Semantic Model |
| Data Source | System |
| Tables + Columns | Table + Column assets |
| Dimensions | Data Attribute assets |
| Measures | Metric assets |
| KPIs | KPI assets |
| Glossary terms | Business Term assets |
| Downstream assets (dashboards, reports, APIs) | Report assets |
| Aggregates | Table assets (materialized) |
| Data tags | Data Classification assets |
| Materialisation targets (technical export only) | Data Store assets |

Every downstream asset uses the same default asset type (`Report`), whatever kind of consumer it represents; if your Collibra operating model separates dashboards from reports or applications, override the asset type as described in Step 4.

Each asset carries its Tessallite attributes (descriptions, types, formulas, visibility). Relationships link assets together — for example, a Metric "is based on" a Measure, which "is source of" a Column.

The preview represents ownership as Collibra responsibilities for objects that carry an explicit owner: **KPIs** and **downstream assets** (reports, dashboards, applications). Measures and dimensions do not carry an owner field, so their preview records have no responsibility. A KPI responsibility contains its Tessallite user identifier; compare these values with your Collibra users or groups when reviewing the mapping.

Lifecycle statuses are mapped automatically:
- Deployed models → **Accepted**
- Draft/unpublished → **Candidate**
- Hidden objects → **Candidate** (technical metadata)
- Deprecated/removed → **Deprecated**

## Key difference from Solidatus

Solidatus is a **lineage graph** — the main deliverable is a visual map of nodes and edges.

Collibra is a **governance operating system** — the main deliverable is a governed catalog with assets, attributes, relations, responsibilities, statuses, and classifications.

The Collibra preview includes ownership, stewardship, classifications, and lifecycle states.

## Step-by-step: Set up a dry run

### Step 1 — Get your Collibra details

Before you start, ask your Collibra administrator for:

- **Base URL** — the web address of your Collibra instance (e.g., `https://your-company.collibra.com`)
- **API Token** — a service account token with import permissions
- **Community ID** — the Collibra Community where assets will be placed
- **Domain ID** — the Collibra Domain within that Community

### Step 2 — Open Model Settings

1. In Tessallite, open the project and model you want to sync.
2. Click the **gear icon** (⚙) in the top-right corner of the Model Builder.
3. The Model Configuration drawer opens.

### Step 3 — Navigate to the Collibra tab

1. In the settings drawer, scroll the tabs until you see **Collibra**.
2. Click the Collibra tab.

The tab appears only for users who may author this model. Creating, editing,
deleting, activating and deactivating a connection require a tenant admin;
Test Connection and Dry Run require a modeller; the preview, run history and
mapping lists are readable by any user who can open the model.

### Step 4 — Add a connection

1. Click the **Add Connection** button.
2. Fill in the dialog:
   - **Display Name** — a friendly name like "Collibra Production"
   - **Base URL** — the URL from Step 1
   - **API Token** — the token from Step 1 (kept encrypted)
   - **Community ID** — the Collibra Community ID from Step 1
   - **Domain ID** — the Collibra Domain ID from Step 1
3. Click **Save**.

The dialog collects those five values and nothing else. A connection can also
carry custom asset-type, relation-type and responsibility-role names for a
Collibra operating model that does not use the defaults, but those overrides
are not editable in this dialog: set them with the Collibra configuration API
(`PUT /api/v1/projects/{project_id}/models/{model_id}/collibra/config/{connection_id}`,
fields `asset_type_mapping`, `relation_type_mapping`,
`responsibility_mapping`). The effective mapping — defaults merged with your
overrides — is readable at
`GET /api/v1/projects/{project_id}/models/{model_id}/collibra/asset-types?connection_id={connection_id}`.

### Step 5 — Test the connection

1. Click the **Test Connection** button.
2. The check validates saved settings locally. It does not contact Collibra or verify the URL, token, Community ID, or Domain ID against the remote service.
3. Read the informational notice as a configuration check, not a remote connection result.

### Step 6 — Preview what will be exported

1. Click the **Preview Export** button.
2. Tessallite builds the governance graph and shows you:
   - How many **assets** will be created (metrics, dimensions, tables, etc.)
   - How many **relations** will be created (relationships between them)
   - How many **responsibilities** will be assigned (ownership mappings)
3. The preview breaks down counts by asset type so you can verify coverage.

Preview and sync use the same export rules for matching options. The payload includes approved, current glossary terms and links tables to their source systems. It omits properties managed by Collibra. A preview creates no run or remote request.

### Step 7 — Dry run

1. Click the **Dry Run** button.
2. Tessallite builds the graph and Collibra-shaped assets, relations and responsibilities locally. It does not send them to Collibra.
3. A row appears in **Run History** with mode `Dry run`, status `Succeeded`, the asset and relation counts, the model snapshot the run was built from, and any governance warnings.

Starting a sync records its diagnostics and marks interrupted runs older than two hours as failed. Browsing run history only reads the records.

## Preview and dry run scope

Everything here works today. It reads your model and computes the governance
payload locally — nothing is sent to Collibra.

1. **Build governance graph** — reads all model objects from the snapshot.
2. **Map to Collibra format** — converts to assets (with attributes + status), relations, and responsibilities.
3. **Hash every object** — records a SHA256 fingerprint in the local preview.
4. **Record the run** — saves the run in history with the exact model snapshot it was built from, the asset/relation counts, and any governance warnings.

The dry run computes what a push *would* do; it does not contact Collibra and
does not create, update, or deprecate anything remotely.

Every dry run reports its objects as *new* because no remote baseline is stored.
The dry run neither creates remote objects nor records remote deprecations.

## Metadata authority

For each project you choose which system owns four properties of every object: **Description**, **Owner**, **Formula** and **Format**. Open **Model Settings > Metadata authority**. When Collibra owns a property, Tessallite leaves it out of the export payload, and the Model Builder marks the field "Managed in Collibra". This connection does not read values back from Collibra.

## Tips and best practices

- **Export the deployed version** — Preview and dry run use the deployed model state by default. Draft changes won't appear until deployed (or unless you enable "export draft").
- **Ownership flows through** — KPIs with an owner and downstream assets with an owner become Collibra responsibilities in the payload. Measures and dimensions have no owner field, so they export without a responsibility.
- **Read the governance warnings** — A dry run flags objects missing a description or owner, and KPIs / calculated measures whose expression could not be fully resolved.
- **Check the recorded snapshot** — Each run records the exact model snapshot it was built from.
- **Business vs Technical** — The export supports separate business and technical views. Hidden columns are included in technical exports with `is_hidden = true` metadata.
- **Asset type mappings** — If your organization uses custom asset types, set per-connection overrides through the configuration API shown in Step 4.

## Troubleshooting (preview / dry run)

These checks cover local preview and dry run. Neither action contacts Collibra.

| Problem | Likely cause | Solution |
|---|---|---|
| "Connection not found" | No connection configured | Click Add Connection first |
| "Model not found" | Not inside a model | Open a model in Model Builder |
| Preview shows 0 assets | Model has no objects yet | Add tables, measures, dimensions first |
| Preview warns about unresolved KPI/measure lineage | A KPI or calculated-measure expression references a measure that is missing or misspelled | Open the measure/KPI and fix the reference |
| "Model not deployed" warning | Model has no deployed version | Deploy the model first |
| Preview shows a Collibra asset type your operating model does not have | Your Collibra setup renames or omits the default types | Set per-connection type overrides through the configuration API in Step 4. The local Test Connection action does not inspect remote asset types. |

## Related

- [Solidatus Integration](solidatus-integration.md) — The equivalent integration for Solidatus lineage platform
- [Model Configuration](../admin/model-configuration.md) — All model-level settings
- [Business Glossary](../modelling/business-glossary.md) — Manage business terms
- [Usage & Downstream Assets](../modelling/usage-downstream-assets.md) — Tag dashboards, reports, and APIs
- [API Reference](api-reference.md) — REST API documentation

---

← [Solidatus Integration](solidatus-integration.md) | [Home](../index.md) | [Excel Connection Problems →](../troubleshooting/excel-connection-problems.md)
