---
title: "Metadata Authority, Git and Imports"
audience: modeller
area: modelling
updated: 2026-09-28
---

## What this covers

Three project-level controls for where model definitions live: which system **owns** each descriptive property, a **Git** repository that receives every save and deploy, and the **import parameters** for dbt, Cube and AtScale files.

---

## Metadata authority

When a data catalog (Collibra or Solidatus) is connected, both it and Tessallite can hold a field's description, owner, formula and format. Metadata authority says which one is the source of truth.

1. Open any model in the Model Builder, then the model configuration (gear icon), tab **Metadata authority**.
2. For each of **Description**, **Owner**, **Formula** and **Format**, choose **Tessallite**, **Collibra** or **Solidatus**. The choice applies to every model in the project.

What changes:

- A property owned by a catalog is **not pushed** to that catalog from Tessallite.
- Dimension and measure editors show a note on that property, for example *Managed in Collibra*.
- Catalog-owned values are not read back into Tessallite by these connections.

The separate **Data catalog** import (DataHub, OpenMetadata, or Alation) creates a new undeployed model. It imports table, dimension, and measure descriptions when the catalog supplies them. In the model's **Metadata authority** tab, **Last catalog import for this model** lists each imported description, its catalog type, and the import time. The catalog APIs used by this importer do not supply a version, so the time is shown instead. This record describes the draft import; it does not mean Collibra or Solidatus has been read back, and it does not change a served model until you save and deploy the new model. API tokens and catalog URLs are not shown.

---

## Git integration

A project can record each save and restore in Git and tag the saved version when it is deployed.

1. Open the project settings (gear icon on the project page), group **Administration**, **Git Integration**.
2. Enter the **Remote repository URL** (with a scheme and without credentials), the **Branch**, and a **Personal access token** with write access.
3. Click **Test connection**, then **Save**.

Git runs during a save, restore, deploy, retry or timeline read. Tessallite uses a temporary repository and deletes it after each operation. The timeline includes versions synced by tag alone. Retrying an older save does not roll back the branch. The token is stored encrypted and sent only as a request header, never in the URL. If two saves race, the second push is retried once on the new branch head. Leave the fields empty to stop committing.

In **Versions > History**, each saved version shows its Git save outcome. The currently serving version also shows its Git deploy-tag outcome. **Synced**, **Failed**, **Not configured**, and **Not recorded** describe Git only: a failed push does not undo a successful Tessallite save or deploy. A modeller can use **Retry Git save**, then **Retry Git deploy** for the currently serving version. The server's Git attempt limit applies separately to save and deploy and includes the initial attempt. Retrying leaves the saved model and deployment in place. The error label identifies an unavailable remote, rejected credentials, or a concurrent push without showing credentials.

In **Versions > Timeline**, use **View changes** to compare a commit with the preceding entry. The timeline reports a failed history or comparison request and lets you retry. Git records row security rules, persona settings, column hide flags, classification tags, persona tag restrictions and KPI definitions in the model YAML. Use a repository whose readers are authorised to see those definitions. The `git_history` section is for reviewing changes. Use a JSON project bundle to transfer those definitions. Saved versions leave out acceleration artifacts such as aggregates and pocket tables.

---

## Import parameters

Model imports from dbt, Cube and AtScale take two optional parameters, in the project's **Import / Export** dialog after choosing the format:

| Field | Effect |
|---|---|
| **Model name (optional)** | Names the new model. Used only for a file that holds one model; otherwise each model keeps the name in the file. |
| **Connection (optional)** | One of the project's connections, or *New unconfigured connection* (configure it after the import). |

Every import creates a new model; it never changes an existing one. The new model starts with the [fact groups](fact-groups-and-drill-across.md) the Assistant suggests.

---

## Related

- [Collibra Integration](../integrations/collibra-integration.md)
- [Solidatus Integration](../integrations/solidatus-integration.md)
- [Import from dbt](import-from-dbt.md)
- [Export and Import a Project](export-and-import-a-project.md)

---

← [Export and Import a Project](export-and-import-a-project.md) | [Home](../index.md) | [Import from dbt →](import-from-dbt.md)
