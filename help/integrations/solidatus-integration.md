# Solidatus Integration

Status: active. Updated 2026-06-13.

## What it is

The Solidatus integration builds a Solidatus-shaped lineage preview of your Tessallite semantic model, showing how metrics, dimensions, KPIs, and downstream reports connect to their sources.

Preview and Dry Run compute the graph locally. They do not contact Solidatus or change its lineage graph.

Inactive connections refuse Test Connection and Dry Run. Enable the connection before using either action.

## Who it is for

- **Modellers** who want to inspect how their semantic models map to a lineage graph
- **Tenant Admins** who configure the connection to the Solidatus instance
- **Governance teams** who review lineage mappings

## What the preview contains

When you preview or dry-run a model export, Tessallite maps these objects into Solidatus-shaped graph nodes and edges:

| Tessallite object | Solidatus representation |
|---|---|
| Project | Business Domain |
| Model | Semantic Model |
| Data Source | Source System |
| Tables + Columns | Table + Column nodes |
| Dimensions | Dimension nodes |
| Measures | Metric nodes |
| KPIs | KPI nodes |
| Glossary terms | Business Term nodes |
| Downstream assets | Consumer Asset nodes (dashboards, reports, APIs) |
| Aggregates | Materialized Aggregate nodes |
| Data tags | Governance Tag nodes |
| Materialisation targets (technical export only) | Data Store nodes |

Relationships (edges) connect these nodes — for example, a Source System "contains" a Table, which "contains" Columns, which "define" Dimensions and Measures.

The node and edge type names above are fixed defaults. Unlike Collibra, a Solidatus connection does not carry per-connection type overrides, so every export uses these names.

## Step-by-step: Set up a dry run

### Step 1 — Get your Solidatus details

Before you start, ask your Solidatus administrator for:

- **Base URL** — the web address of your Solidatus instance (e.g., `https://customer.solidatus.example.com`)
- **API Token** — a service account token that can import models
- **Workspace ID** — the Solidatus workspace or model where Tessallite objects will land
- **Model Ref** — a name for the Tessallite model inside Solidatus (e.g., `tessallite-sales-domain`)

### Step 2 — Open Model Settings

1. In Tessallite, open the project and model you want to sync.
2. Click the **gear icon** (⚙) in the top-right corner of the Model Builder.
3. The Model Configuration drawer opens.

### Step 3 — Navigate to the Solidatus tab

1. In the settings drawer, scroll the tabs at the top until you see **Solidatus**.
2. Click the Solidatus tab.

If you don't see the Solidatus tab, make sure you are inside a model (not just a project). The tab only appears when a model is selected and only for users who may author that model.

Creating, editing, deleting, activating and deactivating a connection require a
tenant admin; Test Connection and Dry Run require a modeller; the preview, run
history and mapping lists are readable by any user who can open the model.

### Step 4 — Add a connection

1. Click the **Add Connection** button.
2. Fill in the dialog:
   - **Display Name** — a friendly name like "Solidatus Production"
   - **Base URL** — the URL from Step 1
   - **API Token** — the token from Step 1 (kept encrypted — never shown again)
   - **Workspace ID** — the workspace ID from Step 1 (optional)
   - **Model Ref** — a reference name for this model in Solidatus (optional)
3. Click **Save**.

### Step 5 — Test the connection

1. Click the **Test Connection** button.
2. The check validates saved settings locally. It does not contact Solidatus or verify the URL or token against the remote service.
3. Read the informational notice as a configuration check, not a remote connection result.

### Step 6 — Preview what will be exported

1. Click the **Preview Export** button.
2. Tessallite builds the governance graph from your model and shows you:
   - How many **nodes** will be exported (tables, columns, measures, etc.)
   - How many **edges** will be exported (relationships between them)
3. Review the counts to make sure everything looks right.

Preview and sync use the same export rules for matching options. The payload includes approved, current glossary terms and links tables to their source systems. It omits properties managed by Solidatus. A preview creates no run or remote request.

### Step 7 — Dry run

1. Click the **Dry Run** button.
2. Tessallite builds the graph and maps it to Solidatus format locally. It does not send the nodes or edges to Solidatus.
3. A row appears in **Run History** with mode `Dry run`, status `Succeeded`, the node and edge counts, the model snapshot the run was built from, and any governance warnings.

Starting a sync records its diagnostics and marks interrupted runs older than two hours as failed. Browsing run history only reads the records.

## Preview and dry run scope

Everything in this section works today. It reads your model and computes the
governance graph locally — nothing is sent to Solidatus.

Each time you preview or dry-run, Tessallite:

1. **Builds a governance graph** — reads every table, column, dimension, measure, KPI, glossary term, downstream asset, aggregate, and data tag from your model.
2. **Maps to Solidatus format** — converts each Tessallite object into a Solidatus node or edge.
3. **Hashes every object** — records a SHA256 fingerprint of each node and edge in the local preview.
4. **Records the run** — saves the run in history with the exact model snapshot it was built from, the node/edge counts, and any governance warnings (for example, a KPI whose expression references a measure that is missing).

The dry run computes what a push *would* do; it does not contact Solidatus and
does not create, update, or deprecate anything remotely.

Every dry run reports its objects as *new* because no remote baseline is stored.
The dry run neither changes the remote graph nor records remote deprecations.

## Metadata authority

For each project you choose which system owns four properties of every object: **Description**, **Owner**, **Formula** and **Format**. Open **Model Settings > Metadata authority**. When Solidatus owns a property, Tessallite leaves it out of the export payload, and the Model Builder marks the field "Managed in Solidatus". This connection does not read values back from Solidatus.

## Tips and best practices

- **Export the deployed version** — Preview and dry run use the deployed version of your model by default. If you make changes but haven't deployed yet, they won't appear unless you enable "export draft".
- **Run a preview first** — Always preview to check that the counts make sense.
- **Use dry run before a big change** — See what would change before it changes.
- **Read the governance warnings** — A dry run flags objects missing a description or owner, and KPIs / calculated measures whose expression could not be fully resolved. Review and correct the model before using the preview as a governance reference.
- **Check the recorded snapshot** — Each run records the exact model snapshot it was built from, so you can prove which model version a preview came from.
- **Token security** — Your Solidatus API token is encrypted before storage and never returned by the API. If you need to update it, use the Edit button and enter a new token.

## Troubleshooting (preview / dry run)

These checks cover local preview and dry run. Neither action contacts Solidatus.

| Problem | Likely cause | Solution |
|---|---|---|
| "Connection not found" | No connection configured | Click Add Connection first |
| "Model not found" | Not inside a model | Open a model in Model Builder |
| Preview shows 0 nodes | Model has no objects yet | Add tables, measures, dimensions first |
| Preview warns about unresolved KPI/measure lineage | A KPI or calculated-measure expression references a measure that is missing or misspelled | Open the measure/KPI and fix the reference |
| "Model not deployed" warning | Model has no deployed version | Deploy the model first, or enable export_draft |

## Related

- [Collibra Integration](collibra-integration.md) — The equivalent integration for Collibra governance platform
- [Model Configuration](../admin/model-configuration.md) — All model-level settings
- [View Model Lineage](../modelling/view-model-lineage.md) — View lineage within Tessallite
- [API Reference](api-reference.md) — REST API documentation

---

← [MCP Server](mcp-server.md) | [Home](../index.md) | [Collibra Integration →](collibra-integration.md)
