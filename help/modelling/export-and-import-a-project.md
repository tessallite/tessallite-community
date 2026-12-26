---
title: "Export and Import a Project"
audience: tenant-admin
area: modelling
updated: 2026-12-13
---

## What this covers

Project-level export captures an entire project as a single JSON file: every model, connection, LLM configuration, agent setup, composite-measure definition, and project setting. You can import this bundle to create a brand-new project in the same tenant (or a different one), or to replace an existing project wholesale. This is the recommended way to promote a project between environments (dev, UAT, prod) and to snapshot before destructive testing.

This article covers export options, the import workflow, how connections and credentials are handled, and what happens to materialized objects after import.

---

## When to use project export vs model export

| Scenario | Use |
|---|---|
| Move one model between projects | [Model export](export-and-import-a-model.md) |
| Promote an entire project (all models, config, connections) to another environment | Project export |
| Snapshot a project before running destructive automated tests | Project export |
| Back up a single model before editing | [Model export](export-and-import-a-model.md) |
| Clone a project within the same tenant under a different slug | Project export in create mode |

---

## Before you start

- **Export** requires the Admin role on the project.
- **Import** requires Tenant Admin or System Admin privileges.
- If you plan to include credentials in the export, choose a passphrase at least 8 characters long. You will need the same passphrase on import.
- For a locked hosted-demo tenant, Tessallite rejects credential-bearing exports before loading credential keys or project data. This applies when the tenant is listed in `DEMO_SOURCE_LOCKED_TENANTS` or is classified as a demo by its licence.
- Metadata-only export remains available to an authorized project admin for a locked hosted-demo tenant.

---

## Opening the dialog

Project import and export are accessed from a single **Import / Export** button (swap-arrows icon) in the Explorer sidebar, below the tenant card. This button is visible to admin users only. Clicking it opens a dialog with two tabs: **Import** and **Export**.

---

## Exporting a project

1. In the Explorer sidebar, click the **Import / Export** button.
2. Switch to the **Export** tab.
3. Select the project you want to export from the dropdown.
4. Choose which sections to include under **Included in export**:

| Section | Default | What it contains |
|---|---|---|
| Connections | On | Connection configs (host, port, database, etc.) |
| LLM Configurations | On | AI provider endpoints, model names, parameters |
| Agent Configuration | On | Agent persona, judge rubrics, model contexts, webhook URL |
| Composite Measure Definitions | On | The operand definitions and expressions of the project's composite measures |
| Project Settings | On | All key-value project settings |
| Access Bindings | Off | User-role assignments for the project and its models |

5. Optionally check **Include credentials (connections, API keys)**. When enabled, two passphrase fields appear. Enter and confirm a passphrase (minimum 8 characters). Credentials are encrypted with this passphrase using PBKDF2 key derivation and Fernet symmetric encryption. Without the passphrase, the encrypted data is unreadable.
6. Click **Export**. The browser downloads a file named `{slug}-export-{date}.json`.

Models are always included regardless of section selection.

The project's Git access token is included only when **Include credentials** is checked and **Project settings** is selected. It uses the same passphrase protection as connection credentials. Without credentials, only the Git address and branch travel; enter a token in the imported project's Git settings if needed. Import refuses older bundles containing an installation-encrypted Git token: export again, or remove the `encrypted_token` field from the Git setting and enter a new token after import.

---

## What is and is not in a project export

| In the export | Not in the export |
|---|---|
| Project metadata (slug, display name, active flag) | Source data, target data, query results |
| All models with full snapshots and version history | Query logs, miss logs, alert history |
| Connection configurations | System-level and tenant-level settings |
| LLM provider configurations | Materialized aggregate data |
| Agent configuration, rubrics, model contexts | Agent conversation history |
| Composite measure definitions | Scheduler run history |
| Project settings | Pocket table data |
| Access bindings (optional) | |
| Credentials (optional, encrypted) | |

---

## Importing a project

1. In the Explorer sidebar, click the **Import / Export** button. The dialog opens on the **Import** tab by default.
2. Click **Choose project export file (.json)** and select the bundle.
3. The dialog shows a summary: project name, model count, included sections, and whether credentials are present.
4. If the bundle includes credentials, enter the passphrase used during export.
5. Choose an import mode:

### Create new project

Creates a fresh project. The slug defaults to the exported slug but can be overridden. If the slug already exists in the tenant, the import fails with an error asking you to choose a different slug or use replace mode. A name that the import creates cannot hold two underscores in a row, because Excel and Power BI use them to separate the workspace, project and model names. If the exported project or a model has such a name, the import is refused and shows that name: give it another slug in step 6.

### Replace existing project

Deletes all existing content in the target project (models, connections, LLM configs, agent config, composite measure definitions, settings, access bindings) and restores everything from the bundle. The project slug must match an existing project. A confirmation dialog warns that this action cannot be undone.

6. Optionally override slugs:
   - **Project slug** and **display name**: change the target project identity.
   - **Model slug overrides**: expand the model slug section to rename individual models on import.

7. **Connection mapping**: if the bundle includes connections, the dialog shows each exported connection with its type. Connections are resolved in this order:
   - If credentials are included, each connection can be created new or mapped to an existing connection.
   - If credentials are not included, each connection must be mapped to an existing connection of matching type.
   - When creating new connections from a bundle with credentials, the credentials are decrypted with your passphrase and re-encrypted under the target tenant's system key.

8. Optionally check **Override existing connections with exported credentials** to update credentials on mapped connections.

9. **Preview before applying.** Click **Preview plan** before you import. The preview runs the import against the target and then undoes it, so it reports every warning and every refusal the import itself would give, and it keeps nothing. It also returns a *plan* showing how many objects in each section (models, connections, personas, and so on) would be deleted and recreated. For a bundle with credentials, enter the passphrase first: the preview decrypts the credentials as the import does. Selecting a new file or changing any import option clears the plan. Preview again before confirming. Review the plan and the warnings; if they look right, run the real import.

When replacement would remove an existing Git access token, the preview names the credential reset and requires a separate acknowledgement before Import is enabled. This applies even when the imported Git address is unchanged. After import, configure a new token before authenticated Git saves or deployments. API clients must send `acknowledge_git_credential_reset: true` for this reset. Invalid or empty encrypted Git credentials are refused before replacement writes any project content.

10. Click **Import**.

Preview and import identify invalid or retired project settings before writing any changes. Export the project again to omit retired settings. The configured JIT default role travels with the project settings. A Git remote carries its address and branch, and a Git token travels only in a passphrase-protected export.

Preview and import refuse a bundle that names an unknown section, or that holds data in a section it does not list as included. Agent settings in the bundle must be values the agent settings screen accepts, and a webhook address must pass the same outbound-address check. An enabled agent needs an answer provider and at least one allowed model in the destination project. Include those dependencies in the export or disable the agent before exporting. Review any optional references that could not be restored in the import warnings and in Model Health for the imported models. Each access binding needs a user and one of the project roles (Admin, Modeler, Viewer or Model viewer). The message names every refused value.

A persona audience role, or a row security rule's role or directory group, that this tenant does not carry is imported as written. The import result lists each one, and Model Health records it for review. A role is carried when Tessallite issues it, or a local user or group mapping in this tenant holds it; a group is carried when a group mapping names it.

Preview and import warn when the imported default sign-in role conflicts with a default in another project in this tenant. Tessallite preserves the imported setting and records the warning in Model Health where a model is available. Sign-ins that need the default can fail until the defaults agree.

Before applying either mode, Tessallite validates every composite measure definition in the bundle. Operands are remapped to the new model IDs, and their measure and combine references must resolve against the imported model definitions. If a definition is malformed or names a model that is not in the bundle, the whole import stops before creating or deleting project content. The error identifies the recipe and exact JSON path.

A measure's display format must be one the measure editor offers, such as `decimal_2dp`, `integer` or `currency`. An export that stores a spreadsheet pattern instead, such as `#,##0.00`, is refused and the message names the measure; use `decimal_2dp` for `#,##0.00` and `integer` for `#,##0`. A currency pattern such as `$#,##0.00` is never converted, because the `currency` format shows amounts in the model's own currency; choose `currency` on the measure yourself when the model's currency is the one you want. On upgrade, stored measures and saved versions with a matching format are converted; unmatched patterns remain and must be corrected before import or restore. AtScale, Cube and YAML imports convert patterns with a matching format. An AtScale or Cube format with no match is imported unformatted with a warning. The same rule applies when you edit the measure, so an imported measure can always be saved again.

Imported pocket settings are checked too. The number of days to keep a pocket must be positive, and an enabled refresh schedule needs a valid schedule expression. If a pocket is refused, the message names it and the setting to repair. Correct the setting in the original project and export again, or correct the export file, then preview and retry. A refused import creates nothing and leaves an existing project unchanged.

A very large file with many saved versions can briefly delay other requests while it is read, even during a preview. Import large histories at a quiet time when possible. A preview still leaves the project unchanged.

---

## After import

After a successful import, the dialog shows a summary with any warnings and required actions.

### What resets on import

- **Aggregates** are set to **pending**. They need a refresh cycle to build their physical tables. An aggregate that does not fit its imported model is not created; the import result lists it with the reason.
- **Pocket tables** are set to **stale**. They rebuild on the next scheduled or manual refresh.
- **Deployed version** is cleared. Each imported model starts as an undeployed draft. You must explicitly deploy each model before it serves queries through BI tools or the query router.

### Why materialized objects reset

Aggregates and pockets are physical tables in the target database. The exported bundle contains their definitions (which measures, which dimensions, which refresh schedule) but not the data. Resetting their status tells the scheduler to rebuild them from scratch against the target's actual data connections.

A bundle exported before aggregates became model objects may assign an aggregate to a persona. The aggregate imports as a model aggregate that every persona uses, with each persona's own access rules applied when its query reads it. The models' persona definitions and access rules import as before.

### Post-import checklist

1. Review any warnings shown in the import result.
2. For each model: open the Model Builder, verify the data source connections are correct, then Save and Deploy.
3. If the project uses the conversational agent, verify the LLM configuration and re-test the agent.
4. Refresh the imported aggregates after deployment. For pockets, open each model's **Pockets** panel and choose **Rebuild** for each pocket. Aggregate refresh does not rebuild pockets.

---

## Tips

- Export bundles are stable JSON. You can commit them to version control for auditing or rollback.
- Use create mode for environment promotion (dev to UAT) and replace mode for resetting a project to a known state.
- When credentials are not included, you must have matching connections already set up in the target tenant before importing.
- Access bindings reference users by identity (email). If a user does not exist in the target tenant, the binding is skipped with a warning. A binding without a model applies to the whole project. A binding for one model stays on that model even when you rename it on import; if the bundle does not contain that model, the binding is skipped with a warning. A binding whose model entry is malformed stops the import.
- The import runs in a single database transaction. If any step fails, everything rolls back cleanly.

---

## Related articles

- [Export and Import a Model](export-and-import-a-model.md)
- [Save and Version a Model](save-and-version-a-model.md)
- [Deploy a Model](deploy-a-model.md)
- [Project Settings](../admin/project-settings.md)

---

← [Export and Import a Model](export-and-import-a-model.md) | [Home](../index.md) | [Metadata Authority, Git and Imports →](metadata-authority-git-and-imports.md)
