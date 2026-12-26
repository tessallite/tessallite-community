---
title: "Deploy a Model"
audience: modeller
area: modelling
updated: 2026-04-18
---

![Model Builder toolbar showing the Deploy and Undeploy buttons.](../assets/screencaps/model-builder-toolbar-deploy.png)

## What this covers

A model in Tessallite is in one of two states: **Deployed** or **Ready**. Only deployed models are visible to BI tools (Excel, Power BI), accept queries through the query router, and have their aggregates refreshed by the scheduler. Ready models are draft state — you can edit them freely, but nothing downstream sees them. This article covers deploying, undeploying, and the difference between the two states.

---

## Before you start

- You must have at least one saved version. Click **Save** first if the status chip reads **Edited** or **Empty**. See [Save and Version a Model](save-and-version-a-model.md).
- The Deploy and Undeploy buttons appear on the Model Builder top toolbar **and** on each model card in the project Explorer, so you can deploy or undeploy without opening the Builder.

---

## Deploying a model

1. Open the Model Builder.
2. Make sure the status chip reads **Saved v{N}** (not **Edited** — Tessallite refuses to deploy edited state, because there is no version to deploy).
3. Click the **Deploy** button (Publish icon, an arrow pointing up to a bar). Tessallite asks you to confirm the version it will publish, **Deploy v{N}**, the latest saved version. On confirmation it sets the model's deploy pointer to exactly that version and stamps `last_deployed_at`. If another modeller saves a newer version while the confirmation is open, the version you confirmed is still the one published, and the newer version stays available to deploy. If the confirmed version can no longer be deployed, nothing is published and the model is refreshed so you can choose again.
4. The status chip changes to **Deployed v{N}**.
5. Within seconds the query router, scheduler, and XMLA gateway start serving the model.

If the model has never been saved, clicking Deploy first prompts you to confirm Save-and-Deploy in one click.

When deployment reports a shared dimension binding that is missing or cannot be used, check the version deployed for the named operand. That version must contain the binding, the dimension it binds with that dimension's key column and, when the calculation lines up at a coarser level, a hierarchy whose levels roll the key up to that level. Save and deploy an operand version that contains them, then retry. Saving and importing a calculation refuse the same binding problems. If deployment is refused, the model keeps its current deployed version.

### Models that share a calculation

A shared calculation that is not a composite measure is saved into every model it reads. When one of those models is deployed, each other model it reads is checked against one version:

- a deployed model: its deployed version;
- a model that was deployed before and is now undeployed: the version it last deployed, even when a newer saved version holds the measures the calculation needs;
- a model that has never been deployed: its latest saved version.

Two models that have never been deployed can therefore be deployed in either order when their latest saved versions are compatible. Once a model has been deployed, measures added to it later count only after a version that holds them is deployed. Publish the ordinary measures first: save and deploy each model with its new measures, then create the calculation, and save and deploy each model again.

If both models were deployed before, are now undeployed, and the calculation reads measures added to each since then, both deployments are refused. To recover:

1. In the first model, open the **Versions** dialog and deploy a version that holds its new measures and was saved before the calculation was created. If there is no such version, delete the calculation, then save and deploy the first model.
2. Deploy the second model. If you deleted the calculation, create it again first and save the second model.
3. Save and deploy the first model again, so that it carries the calculation too.

Reports that use the calculation can run once all its operand models are deployed. A composite measure is stricter: every other model it reads must already be deployed. See "Deploying a composite measure" in [Define Measures](define-measures.md).

---

## Undeploying a model

1. Open the Model Builder for a deployed model.
2. Click the **Undeploy** button (stop icon).
3. Type `undeploy` in the confirmation box and click **Undeploy**.
4. The deploy pointer is cleared. BI tools stop seeing the model immediately. The scheduler stops refreshing its aggregates.

The model's saved versions stay intact. You can re-deploy any of them later via the Versions dialog.

---

## Deploying or undeploying from the Explorer

![Two model cards in the project Explorer — one Deployed with an Undeploy button, one Ready with a Deploy button.](../assets/screencaps/explorer-card-deploy-button.jpg)

Each model card in the project Explorer shows the deploy actions that apply to it:

- **Deploy** when the model is currently undeployed, or when it has a saved version newer than the deployed one; in that case Deploy appears beside Undeploy. Clicking it deploys the latest saved version shown for the model. For a deployed model it first asks you to confirm that version, and publishes exactly the version you confirmed. If the model has no saved versions yet, the click surfaces the same error you would see in the Model Builder and the card stays unchanged.
- **Undeploy** when the model is currently deployed (outlined button). Clicking it asks for the typed-name confirmation (`undeploy`) and then clears the deploy pointer.

This is useful for oncall scenarios where you just need to flip one model without jumping into the Builder for each one.

---

## Deployed vs Ready

| Behaviour | Deployed | Ready |
|---|---|---|
| Visible to Excel / Power BI / other BI tools | Yes | No (XMLA gateway hides it) |
| Accepts queries from the query router | Yes | No (returns 409) |
| Aggregates refreshed by the scheduler | Yes | No |
| Schema-drift sweep runs against it | Yes | No |
| Editable in Model Builder | Yes (edits are unsaved) | Yes |

---

## What deploying freezes

When you deploy, Tessallite takes a **snapshot** of the model's shape — its measures (names, formulas, aggregation, type), dimensions, hierarchy levels, and which columns are hidden — and serves *that snapshot* to BI tools. This is called **pinning**.

Pinning is what makes your draft edits safe. After a model is deployed you can keep working in the Builder: rename a measure, change a formula from `SUM(amount)` to `SUM(amount) - SUM(discount)`, un-hide a column, add a hierarchy level. **None of those edits reach Excel, Power BI, or the query router until you Save and Deploy again.** BI tools keep seeing the deployed version exactly as it was, so a report never changes underneath the person reading it just because someone happened to be editing the model.

**Named List refresh also stays in the draft.** Refresh computes and stores new
members, but queries continue using the deployed membership. The list editor
explains this before refresh and, after success, tells you to **Save and Deploy**
the model to use the refreshed members in queries.

Governance continues to use the current access rules:

- **Row security and personas** — if you tighten who can see which rows, the new restriction applies on the very next query. A security rule never waits for a redeploy.
- **Column-level security (data tags)** — restricting a tagged column takes effect at once, for the same reason. You should never have to redeploy to *remove* access.

Two other actions apply immediately without a Deploy, because the product treats them as **governance actions** (like un-deploying) rather than definition edits:

- **Deleting a KPI** — removes it from BI tools at once. There is no "undo by not deploying."
- **Deleting a named set** — removes it from Excel and Power BI immediately. Any report referencing it renders empty on the next refresh.

These differ from field edits (renaming a KPI, changing its formula), which DO wait for a Deploy. Deleting the whole object is irreversible outside the deployment cycle.

**Worked example.** You deploy v3 of a Sales model on Monday. On Tuesday you start reworking the Revenue measure but do not Deploy. An analyst querying from Excel all week still sees the v3 Revenue. On Friday your rework is ready; you Save and Deploy, and only then does the new Revenue reach BI tools. But if on Wednesday you had tightened a row-security rule, that restriction would have applied immediately — security is never left waiting.

---

## After deployment

Tessallite checks the definitions used by each aggregate, pocket and materialised Named Query. An unchanged result can keep serving when its build query passes a zero-row check. Tessallite queues replacements for changed results and results it cannot verify, including manually refreshed Named Queries. While a replacement builds, queries use the governed source path.

A draft edit can prevent a refresh without taking a valid deployed result offline. Save and deploy when the draft is ready. If a historical version needs inferred join types, choose a version with explicit joins to stay online, or undeploy to revert and review the inferred joins before publishing.

---

## Choosing which version to deploy

The default Deploy action deploys the *latest* saved version. To deploy an older version:

1. Open the Versions dialog (clock icon).
2. Find the version you want.
3. Click **Deploy** on that row.

The deploy pointer jumps; older saved versions are not deleted.

---

## Tips

- Deploy selects a saved version and keeps your version history.
- Use Undeploy for time-bounded freezes (compliance reviews, model rebuilds in flight).
- After a Save click, the toolbar chip shows whether the deployed version is in sync with the saved one. **Deployed v3 · edited** means: deploy points at v3, but the live state is now ahead of v3 — Save and Deploy again to ship.

---

## Related articles

- [Save and Version a Model](save-and-version-a-model.md)
- [Export and Import a Model](export-and-import-a-model.md)
- [Run a Refresh](run-a-refresh.md)

---

← [Save and Version a Model](save-and-version-a-model.md) | [Home](../index.md) | [Export and Import a Model →](export-and-import-a-model.md)
