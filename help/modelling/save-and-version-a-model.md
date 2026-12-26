---
title: "Save and Version a Model"
audience: modeller
area: modelling
updated: 2026-12-13
---

![Model Builder toolbar showing the Save, Deploy, and Versions buttons.](../assets/screencaps/model-builder-toolbar-save.png)

## History order

Model versions history lists the newest version first, ordered by version number. The Currently serving badge marks the deployed version without changing the order.

## What this covers

Changes become part of the model draft when the server accepts them. The **Save** button in the Model Builder toolbar captures the draft as a version you can restore or redeploy. This article covers when to save, what the version history shows, and how to revert.

---

## Before you start

- Your effective role for the model determines which actions are available.
  - **Viewers and Model Viewers** can list version numbers, authors and save times.
  - **Modellers** can also read save summaries, inspect snapshots and compare versions. They can **Save**, **Deploy** and **Undeploy**.
  - **Admins** can also **Revert** to a saved version.
- Save and Versions buttons appear on the Model Builder top toolbar, next to the model name.

---

## The Save dialog

When you click the **Save** button (disk icon) on the toolbar, Tessallite opens a dialog with two choices:

### Save Canvas Layout Only

Choose this option when you have only rearranged table cards, adjusted the viewport, or edited canvas notes -- and you have not changed any model content (tables, measures, dimensions, joins, etc.).

This option writes your current canvas positions and viewport to the server immediately. It does **not** create a new model version, so the version history stays clean and the version number does not increment.

**When to use it:**
- You dragged tables into a cleaner arrangement and want to preserve the layout.
- You added or edited canvas notes but did not change any model definitions.
- You want to save your visual workspace without cluttering the version timeline.

### Save All Model Changes

Choose this option when you have made substantive model edits -- adding tables, editing measures, defining joins, or any combination of content and layout changes.

This option first saves the canvas layout, then snapshots the entire model state into a new version row. The version number increments and the snapshot appears in the version history.

**When to use it:**
- You added or removed a table, measure, dimension, join, hierarchy, or any other model entity.
- You changed AI scheduler config or model settings. (Aggregates are not part of a version: creating, deleting or rebuilding one leaves nothing to save.)
- You made both layout and content changes in the same editing session.

An optional **Change summary** field appears when this option is selected. Writing a short note (for example, "Added monthly revenue measure") makes it easier to find this version later in the history.

### How the dialog chooses its default

- If you have unsaved model content changes (the toolbar chip reads **Edited**), the dialog defaults to **Save All Model Changes**.
- If only the canvas layout has changed (no content edits), the dialog defaults to **Save Canvas Layout Only**.

You can always switch between the two options before clicking Save.

## Saving a version (step by step)

1. Open the Model Builder for any model.
2. Make whatever edits you intend (add a table, edit a measure, drag table cards on the Canvas).
3. The status chip on the toolbar reads **Edited** with an amber dot whenever the live state differs from the last saved version.
4. Click the **Save** button (disk icon). The Save dialog opens.
5. Choose **Save All Model Changes** (or leave it selected if it is already the default).
6. Optionally type a short summary describing what changed.
7. Click **Save**. Tessallite snapshots the entire per-model state -- tables, columns, joins, dimensions, measures, hierarchies, UDAs, AI scheduler config, model settings, and the canvas layout -- into a new version row. Aggregates are not stored in a version; only an export carries them.
8. The status chip switches to **Saved v{N}** and the dot turns off.

---

## One model in several tabs or with colleagues

All tabs and modellers share the same draft on the server. Leaving Model Builder or signing out keeps changes already applied to that draft, even before you save a version. You can lose edits still waiting to be applied in an open editor. For example, a dimension you added stays in the draft, but a column display name you typed on the **Business Description** tab can be lost if you leave before clicking **Save** in that editor. If a reminder appears, choose **Cancel** to finish those edits first. **Continue** leaves without applying them.

- **Edited** reflects the server's draft, not only this tab. If the draft holds edits that are in no saved version, the chip reads **Edited** when you open the model, whoever made them and even after you closed the browser. Open the **Pending changes** tab to see them before you save, because Save stores the whole draft.
- When the model is being changed in another tab or by another modeller, a notice says so when this tab next checks the server, for example when you return to the tab, and offers **Reload model**. Reload before you edit, so you work on the latest version. You can close the notice; it returns when the model changes again.
- When the model changes in another tab or by another modeller after you opened it, your next change is not saved. A notice says the model changed elsewhere and offers **Reload model**. Changes you made before that are kept. Reload, check the latest version, then make the change again. This keeps an out-of-date screen from overwriting the canvas layout or model objects. A change you made just before leaving the Model Builder that is saved only after you open the model again counts as a change made elsewhere, because the reopened model may not show it.
- Renaming the model or changing its description in Explorer triggers the notice too. Other changes made outside the Model Builder, such as an import, do not.

---

## Viewing version history

1. On the toolbar, click the **Versions** button (clock icon).
2. The Versions dialog lists every saved version with its number, author and save time. Modellers can also read the optional save summary.
3. The version that is currently deployed shows a green badge.
4. Use the **Actions** column at the right edge to deploy a saved version or revert to it. This column stays visible when the rest of the history table is wider than the dialog.

---

## Reviewing and discarding pending changes

At any moment a model can be in three states at once: the **draft** you are editing, the **last saved** version, and the **deployed** version the gateway actually serves. When they drift apart it is easy to lose track of what you have changed but not saved, or saved but not yet deployed. The **Pending changes** tab in the Versions dialog lays this out and lets you throw work away cleanly.

As a modeller, open the Versions dialog (clock icon) and select the **Pending changes** tab. It shows two groups:

- **Unsaved edits** — everything you have changed in the editor since your last Save, compared against the last saved version. These changes stay in the draft when you close the model, but no version contains them until you save.
- **Saved but not deployed** — the difference between your last saved version and the version currently serving queries. These are changes that are safely saved but that live BI users are not seeing yet, until you deploy them. Revert can also change the live version, as explained below.

Each group shows a count and a **Review changes** button. Reviewing opens the same field-by-field difference view you get when comparing two saved versions, so you can see exactly which measures, dimensions, calendars, named queries, and relationships changed before you decide.

When the draft cannot be saved, the toolbar shows “Invalid draft” and disables the ordinary Deploy action. If the draft contains an invalid definition, **Unsaved edits** explains why the comparison is unavailable. You can still review saved changes and use the available discard action to restore the draft.

Access rules are marked **Live access rules** in comparisons and pending changes. Their history helps explain past changes, but current personas, row rules and column restrictions take effect immediately. Reverting a version keeps those current rules; it does not bring back old access.

Revert and Discard unsaved edits check that current row-security rules fit the saved definition. If a rule value falls outside the saved column's type or its source column is missing, the restore leaves the draft and current access rules intact. Select a compatible version, or review and correct the identified rule before retrying.

Revert and Discard unsaved edits keep the model's current connection name. If the saved version refers to a deleted connection or language-model configuration, the restore names the missing dependency and leaves the model untouched. After a successful restore, any retained targets or ignored retired definitions appear in a warning.

Deploy checks enabled role predicates against the selected saved version. If a rule is incompatible, the current version keeps serving and the rule stays in place. Correct the identified rule or select a compatible version before retrying.

### Discard unsaved edits

**Discard unsaved edits** restores the editor to your last saved version and drops everything you changed since. It is offered only while the model is undeployed, because restoring a saved version that is not live also changes live connection and access links. For a deployed model, use **Discard to deployed version** below. Unsaved edits cannot be recovered after discard, so you are asked to confirm first.

### Discard back to the deployed version

**Discard to deployed version** resets the whole draft back to the version that is currently live, throwing away both your unsaved edits and any saved-but-undeployed changes. It is the "start again from what is in production" button for a deployed model, and any modeller can use it after a typed confirmation. Your saved versions are **not** deleted: they stay in the history and can be deployed later. Nothing is published: the deployed version stays live, what the gateway serves does not change, and the aggregate and pocket tables keep serving. Governance (personas, row security, data tags, or certification) is never changed. Each discard is recorded in the audit log.

If the draft's source or target connections differ from the deployed version, the discard is refused without changing anything, because the live tables depend on those connections. Change the connections back first, or ask an administrator to revert to the deployed version.

If the deployed version contains a KPI you deleted, discarding restores its definition to the draft. The KPI stays unpublished until you publish it explicitly. If you withdrew certification before deleting a named list, discard restores the list for editing. Report users can see it again only after certification.

---

A model that has not been deployed shows a neutral setup message: add tables, then save and deploy to run queries. Zero tables, joins, dimensions, measures and aggregates are normal for a new empty model. The warning about results coming from a deployed version applies only when a deployed version exists and differs from the draft.

## Deploy or Revert: which button should I use?

| Button | What it does |
|---|---|
| **Deploy** | Makes the selected saved version the one used by queries, Excel, the scheduler and optimiser. It does not create a new version. |
| **Revert** | Restores the selected older definition into the editable model and saves it as a new version. Later versions remain in history. |

**If the model is already deployed, Revert publishes the restored version after it passes the Deploy checks.** If it is undeployed, it stays undeployed. Revert preserves current security and governance settings, including personas and row-security rules. A version saved before joins declared which rows they keep (its join types read many-to-one, one-to-many and similar) needs inferred join types that could change totals. Revert refuses such a version while the model is deployed and leaves the model, access rules, connections and saved tables unchanged. Undeploy before reverting, then check the inferred join types, save and deploy. An undeployed revert saves the restored version with "join types inferred" in its summary and keeps the model undeployed.

Deploy keeps named-set approval tied to the publication or definition the administrator approved. When earlier history lacks enough detail to verify approval, an administrator can certify the intended publication again.

When a named set already exists, Revert and Discard unsaved edits carry its Shared or Certified status forward only if the restored definition matches an approved definition. A withdrawal or deprecation still applies after the restore. A deprecated set remains available to consumers only if the restored publication was already available to them.

For example, suppose v23 is the latest version:

- **Deploy v22** makes v22 the version serving queries.
- **Revert to v22** creates v24 containing v22's model definition. If the model is already deployed, v24 serves queries once it passes the Deploy checks.

Use **Deploy** to publish a saved version. Use **Revert** to undo model-definition changes.

## Reverting to an older version

Reverting a deployed model runs the usual Deploy checks. If a check refuses publication, the dialog shows the reason, including any measured join effects or blocking fact-group items. The current version keeps serving and Tessallite leaves the draft and version history as they were.

> Reverting preserves every saved version. It brings back an old version's shape by saving it again as a brand-new version on top of your history — so you can return to a later saved version.

1. Open the Versions dialog.
2. Find the version you want to roll back to and click **Revert**.
3. Type `revert to v{N}` in the confirmation box (where N is the version number) and click **Revert**.
4. Tessallite copies the chosen version's definition into the live state and records it as a **new** version at the top of the history (its summary reads "Revert to v{N}"). Every version you already had — including the ones newer than the one you reverted to — stays in the history untouched.
5. Aggregates are not part of a version, so a revert does not remove an aggregate merely because the older version did not list it. Each aggregate is checked against the reverted model. One that still fits is kept. An incompatible aggregate (for example, one whose grouping dimension was removed) is **retired** and its table is dropped. Protected aggregates and aggregates you created by hand are never retired this way: one that no longer fits is kept, **disabled**, with the reason on its card, so you can correct the model or delete it. If Revert publishes a new version, results built for the previous deployment cannot serve the restored version. Tessallite rebuilds eligible aggregates. Pockets and Named Query results follow their refresh policies. If the policy is manual, start the refresh yourself.
6. If the model was deployed when you clicked Revert, the deploy pointer is retargeted to the **new** version Tessallite just created (its shape is what is now live) and `last_deployed_at` is refreshed. Query routing and the XMLA gateway switch to the reverted shape immediately. Models that were undeployed stay undeployed.

Because the revert is itself just another saved version, it is fully reversible: if you change your mind, revert again to whichever version you want. Think of it as "check out an old snapshot and commit it as the new tip", never as "erase what came after".

---

## What is and is not in a version

| In the version | Not in the version |
|---|---|
| Tables, columns, joins, hierarchies, UDAs | Project connections (credentials never leave the source DB) |
| Dimensions, measures | System / tenant / project settings |
| Per-model AI scheduler config and model settings | Query logs, miss logs, alerts |
| Canvas layout (table positions, viewport) | Deployment pointer (lives separately on the model row) |
| | Aggregate definitions and their refresh policies (only an export carries them) |

---

## Git Timeline

When a project Git remote is configured and reachable, saves and restores create remote commits and deploys add tags. Modellers can view the remote history in the **Timeline** tab of the Versions dialog. **History** shows each version's Git sync outcome separately from whether that version is saved or currently serving.

### What the timeline shows

- **Model version commits** (large blue dots) -- created whenever you save all model changes. Each one carries the version number and your optional summary.
- **Layout-only commits** (small grey dots) -- created when you save canvas layout only.
- **Restore commits** (orange dots) -- created when an admin reverts to an older version.
- **Deploy tags** -- a green badge appears on version commits that have been deployed.

### Viewing differences

Click **View changes** to compare a commit with the preceding entry. The diff includes model YAML, canvas layout, row security, persona and column settings, and KPI definitions. If Git cannot load the timeline or a comparison, the dialog shows an error and a retry action.

### Git Integration (Enterprise)

Each project can keep its model history in its own remote Git repository chosen by the administrator. Configure this in **Tenant Admin > Git Integration**:

1. Under **Configure for**, choose the project (or **All projects (tenant default)** for projects without their own repository).
2. Enter the remote repository URL (e.g. `https://github.com/your-org/models.git`) and the branch.
3. Enter a Personal Access Token with push access.
4. Click **Test connection** to verify, then **Save**.

Model saves and restores then push commits, and deploys push tags. Git uses a temporary folder that is deleted afterwards; the token is stored encrypted and never placed in the repository URL. A failed Git push does not undo a Tessallite save or deploy. The History tab shows the failure and offers a bounded retry to a modeller; a deploy-tag retry is available only for the currently serving version after its save is synced.

---

## Tips

- Click Save before any large refactor -- having a clean rollback target is cheaper than reconstructing the change.
- Use the optional summary on Save to record *why* the change was made; the field is plain text and travels with the version row.
- The first time you click Save on an existing model, version 1 captures the current live state.
- After rearranging the canvas for readability, use **Save Canvas Layout Only** to preserve your arrangement without inflating the version count. Other team members who open the model will see your improved layout.
- The canvas layout is also included in every full model version, so you do not need to save layout separately before saving all changes -- **Save All Model Changes** captures both.

---

## Related articles

- [Deploy a Model](deploy-a-model.md)
- [Export and Import a Model](export-and-import-a-model.md)
- [View Model Lineage](view-model-lineage.md)

---

← [View Diagnostics](view-diagnostics.md) | [Home](../index.md) | [Deploy a Model →](deploy-a-model.md)
