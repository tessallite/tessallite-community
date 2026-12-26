---
title: "Model Canvas Tour"
audience: modeller
area: modelling
updated: 2026-10-24
---

## Model Builder layout

**Header.** The header is compact by default: a row that wraps when needed to keep every control available, with the tenant logo, Back, the project and model name, the five tabs, the model status group, **Save**, **Deploy**, **View as**, Search, Help and **More**. **More** holds the **Model enabled** switch, **Versions**, **Import / Export**, **Settings**, notifications, the edition and model-count chips, the language selector and your account menu. The expand button at the end of the row shows the full header: the green app bar with the model search field, the model row with every action as its own button, and the tab row with **View as**. Your choice is remembered.

**Model status group.** The version chip (Empty, Saved v{N}, Edited, Deployed v{N}, and the edited and newer-saved states) sits in one box with the error and warning counts. Edited and stale states are gold with a pencil icon. Click a count to open the validation issue list on the Canvas tab. **Deploy** uses the Publish icon (an arrow pointing up to a bar) and stays disabled while there are unsaved edits. When you save a newer version of a deployed model, Deploy appears alongside Undeploy.

**Toolbelt.** The left toolbelt groups the 28 tools, including a dedicated **Conformed dimensions** panel in **Data Model**. Click a group, or press Enter on it, to open its flyout; choose a tool to open its panel. Up and Down move inside a flyout, Esc closes it and returns focus to the group. The toolbelt and search show Personas and Row Security only if you can read model policies, including during a read-only visit. View as uses your separate persona access.

| Group | Tools |
|---|---|
| Data Sources | Connections, Sources & Targets |
| Data Model | Joins, Dimensions, Conformed dimensions, Hierarchies, Measures, Fact Groups |
| Performance Boosters | Aggregates, Pockets, Named Queries |
| Security | Personas, Row Security |
| Governance | Glossary, Data Tags, Data Quality |
| Lineage & Impact | Lineage, Usage & Downstream, Impact Analysis, Schema Changes |
| Delivery | Endpoints, Saved Queries, Parameters |

Scheduler, Scratchpad and Model Details stay as single buttons. Alerts and Diagnostics are pinned at the bottom. The expand arrow under the toolbelt shows the labels.

**Search.** Press `Ctrl+K` (`Cmd+K` on macOS), or click the search button, to search tools, tables, dimensions, measures, hierarchies and the model settings. Up and Down move, Enter opens, Esc closes. A tool opens its panel; a table switches to the Canvas tab and centres the table; a dimension, measure or hierarchy opens its panel and highlights the row. Search lists only the objects the current **View as** scope can see. If more than eight objects match in a group, the heading tells you to narrow your search.

**Model setup.** A card at the top right of the canvas lists seven setup steps (connect a source, add tables, join tables, add dimensions and measures, group fact tables, secure the model, deploy) and how many are done. **Open** goes to the panel for a step that is not done. A model with one fact table needs no fact group. The automatically seeded Technical persona does not complete the security step. The card appears only when you can edit the model and access project connections. Collapse the card with its arrow; the choice is remembered per model. Close it with **X**; it stays closed while you work in the model and comes back the next time you open the model.

**Table types.** The **Table types** button beside the canvas controls shows the five card badges (Fact, Dimension, Dimension aggregate, Calendar, Unclassified).

**Zoomed out.** Below 50% zoom each card shows its table name in place of its columns. Cards keep their position and size, and join lines keep their routes. Join lines keep the same width on screen at every zoom.

## Working persona and fact group

Use the eye button (**View as**) in the header to choose a persona. When the model has several declared fact groups, the fact group button beside it chooses a **Fact group**; with one fact group or none it is not shown. Each button opens its list as a menu and closes when you choose; it turns gold while a choice is active, and its tooltip names the choice. **View as** lists every persona of the model. The selection is shared by Canvas, Query, KPIs, Analytics, the authoring drawers, Model Details and Glossary for that model. Models used by composite operands have independent choices.

On tabs that use the selection, a gold banner under the header names the selected persona and, on the Canvas tab, says how many tables and fields the scope hides. **Exit persona view** returns to **Automatic (current access)**. Model Health shows diagnostics for the whole model within your access.

**Automatic (current access)** leaves persona resolution to your existing access. In persona dropdowns such as the Query Panel, a single available default persona is shown as a fixed value because Automatic resolves to it. The header keeps its View as icon menu. **Automatic (model context)** leaves fact-group selection to the query owner; it is not unrestricted access or a promise that every combination can run. With one group, its name is shown without a second dropdown; with none, ordinary ungrouped behavior remains. An explicitly selected unknown, deleted or foreign-model group is refused, never replaced by Automatic.

On surfaces you may already inspect, unavailable tables and fields remain gray with a reason. A partly available table keeps its eligible attributes usable while excluded physical columns, user-defined attributes and semantic fields stay disabled. Query catalogues do not gain otherwise hidden or protected metadata just to show it gray.

Disabled means the edit, delete, assignment, drag/connect and query callbacks refuse the target, including keyboard actions and dialogs opened before the selection changed. Changing scope can re-enable a target only when the server's current verdict and your ordinary authoring permission allow it.

Wait for the current selection's metadata before acting. A failed request or an unavailable saved choice does not become broader access. Newly authored draft targets that the deployed owner cannot identify remain unknown/unavailable while scoped; clear the explicit working selection for ordinary draft authoring, or publish the definition through the existing Save/Deploy workflow. Neither changes your permissions.

Raw **Data Preview** is a modelling inspection, not a persona-filtered result. It is unavailable in a scoped working session rather than relabelled as persona output. Use the governed [Query Panel](query-panel.md) or [Measure Query Panel](measure-query-panel.md) to inspect scoped data.

---

## Why the canvas matters

A semantic model is a graph. It has fact tables, dimension tables, joins between them, hierarchies inside the dimensions, and performance artefacts (aggregates, pockets) attached to the facts. Every popular BI tool represents this graph as a list of clickable things in a left sidebar — which works for a five-table model and falls apart at fifty tables.

The **Model Canvas** is Tessallite's answer: a single graph view that shows the model as it actually is. A fact at the centre, dimensions around it, joins as labelled lines, overlays showing which facts have aggregates or pockets, hierarchies rendered inline on dimension nodes, a minimap for large models, and a status bar for "is anything broken right now". It is the default view on Model Builder — before a modeller defines a dimension or a measure, they see the model.

Use the canvas to inspect fact columns, navigate with the minimap and create joins by dragging between columns. You can also view hierarchies, aggregates, pockets and model health.

![The full Model Canvas showing a star schema with a fact node at centre, four surrounding dimensions, inline hierarchy overlay on the date node, aggregate and pocket chips on the fact, a minimap, and a status bar.](../assets/screencaps/canvas-overview.png)

*Figure 1 — The canvas as a single frame. Everything the modeller needs to orient themselves in an unfamiliar model is on this one surface. Full description: [canvas-overview.txt](../assets/screencaps/canvas-overview.txt).*

---

## The fact node

A fact node is a rectangle with three horizontal column segments:

- **Measures (blue strip).** Every measure the model defines over this fact. This is what a BI tool would call "the numbers".
- **Dimensions in use (green strip).** Every column on the fact that participates in a join to a dimension table. This is what a BI tool would call "the slicers".
- **Unused (grey strip, collapsed by default).** Every other column on the fact — internal IDs, audit timestamps, source-system scaffolding. Collapsed because they are rarely interesting, but available at one click when they are.

The three-segment split is not cosmetic. It encodes a decision: when a modeller opens an unfamiliar model, the first three questions they ask are "what does this fact measure?", "what can I slice it by?", and "is there anything else in it?". The canvas puts each answer on its own strip.

**Column cells are interactive.** Click a column in the Dimensions strip to open the join it participates in. Click a column in the Measures strip to open the measure's form. Click a column in the Unused strip to optionally promote it (to a new measure, a new dimension, or to hide it permanently from the view).

---

## Dimension nodes and hierarchies

Dimension nodes are smaller rectangles rendered around the fact. Each shows the dimension's columns in a single list (no three-segment split — dimensions are simpler).

Dimension nodes that participate in a **hierarchy** render the hierarchy inline as a chain of connected pills above the column list — `year → quarter → month → day` for a date dimension, `country → region → city` for a geography. The chain shows the distinct-value count on each level so a modeller can see at a glance whether the hierarchy has the fanout they expect (5 years, 20 quarters, 60 months — or is one of those unexpected?).

![A dimension node showing the hierarchy overlay as a chain of connected pills above the column list, each pill labelled with the column name and distinct-value count.](../assets/screencaps/canvas-hierarchy-overlay.png)

*Figure 2 — The hierarchy overlay on a date dimension. Explicit, visible, queryable — not hidden metadata. Full description: [canvas-hierarchy-overlay.txt](../assets/screencaps/canvas-hierarchy-overlay.txt).*

**Why render the hierarchy on the node.** Hierarchies are the single most common source of "why is my drill-down not working" in BI tools. Most tools hide the hierarchy in a settings panel three clicks deep. Putting it on the node means "does this dimension have a drill-down path?" is answerable by looking, not clicking.

Click any pill to open the hierarchy editor. Click-to-drill in the pivot surface walks this same chain.

---

## Joins — the labelled lines

Joins between fact and dimension nodes are rendered as labelled lines. The label reads `fact.column = dimension.column`. The line's thickness hints at join cardinality (thicker for fan-in; thinner for many-to-many).

Double-click a line to open the join drawer. Right-click to disable, inspect, or delete.

### Drag-to-Join v2

A new join is authored by dragging from a column cell on one node to a column cell on another:

1. Click-and-hold on a fact-node column (e.g. `orders.customer_id`).
2. Drag toward the target dimension node. As you cross the boundary, every non-matching column on the target is dimmed; matching columns (by name and type) get a green acceptance ring.
3. Release on the target column. Tessallite infers the join cardinality (usually `many_to_one` for fact-to-dimension) and opens the join drawer pre-filled so the modeller can confirm or adjust.

![The Drag-to-Join v2 interaction mid-gesture, showing the ghost line from the source column cell to the target column cell, with non-matching columns dimmed and an inferred join-type tooltip.](../assets/screencaps/canvas-drag-to-join.png)

*Figure 3 — Drag-to-Join v2. Joins are authored from data, not from a dropdown. Full description: [canvas-drag-to-join.txt](../assets/screencaps/canvas-drag-to-join.txt).*

The v2 gesture replaces the earlier right-click → "New join" → two-dropdown flow. It is optimised for the common case (fact-to-dimension by shared column name) and falls back cleanly to the manual path for the uncommon (different column names on each side).

---

## Aggregate and pocket overlay chips

Fact nodes carry **overlay chips** in the top-right corner showing every aggregate and every pocket attached to the fact. Each chip carries the artefact name and a type indicator (`agg` for aggregate, `pocket` for pocket). Hover a chip and a popover shows the grain, measures, freshness, and last-build status.

The chips are there because "does this fact have performance artefacts already?" is the question a modeller asks on every new model, and the wrong answer — "I thought there was an aggregate and there isn't" or "I defined one and now I can't find it" — loses a lot of time.

**Chip states:**

- **Green** — aggregate / pocket is up-to-date against the source.
- **Amber** — stale (last build is older than the refresh schedule expects).
- **Red** — failed to build; click the chip for the build error.

Click a chip to open the aggregate or pocket configuration drawer for that artefact.

---

## Minimap

The minimap sits anchored bottom-right of the canvas. It renders the whole model in a reduced 280x180 px frame, with node rectangles colour-coded (fact blue, dimension green, pocket violet). A yellow rectangle inside the minimap shows the current viewport.

**Interactions:**

- **Click anywhere** on the minimap to pan the main canvas to that point.
- **Click-and-drag** inside the yellow rectangle to scrub the viewport around the model.
- **Toggle** the minimap off with the minimap icon in the status bar (small models rarely need it).

The minimap is the feature that makes a 50-table model practical. Without it, "where is the customer dimension again?" is a scroll-and-hunt; with it, it's a one-click jump.

---

## Canvas status bar

The status bar is collapsed by default to a thin strip: **Model summary** on the left and the validation chip on the right, so a new warning is visible without expanding. Click **Model summary** to expand it; the choice is remembered. Expanded, each count (tables, joins, dimensions, measures, aggregates, sources, hierarchies, pockets) is a link that opens its panel, followed by the target state and the selected object.

The badges below describe the model-health summary:

| Badge | What it means |
|---|---|
| `N tables` | Total fact and dimension tables on the model. |
| `N joins` | Active joins. Disabled joins are excluded. |
| `N aggregates (M stale)` | Total aggregates; `stale` count is amber if any aggregate is behind schedule. |
| `N pockets` | Total pockets. |
| `health: green/amber/red` | Overall health rollup — green if no amber or red facets; amber if any aggregate is stale or any join has a warning; red if any artefact failed to build. |
| `last saved N min ago` | Time since the last save of the model definition. |

![The canvas bottom-right quadrant showing the minimap and the status bar with six badges including a stale-aggregate indicator and utility shortcuts.](../assets/screencaps/canvas-minimap-and-status.png)

*Figure 4 — The navigational overview (minimap) and the health-at-a-glance bar. Full description: [canvas-minimap-and-status.txt](../assets/screencaps/canvas-minimap-and-status.txt).*

Click any badge to jump to the matching panel — the aggregates badge opens the Aggregates panel, the joins badge opens a join list, etc. This is the "one-glance → one-click → fix" loop the canvas is designed around.

### The validation chip and tray

On the right-hand end of the status bar sits the **validation chip**. It is the answer to "is anything broken right now":

- When the model is healthy, the chip shows a green check and **"No validation issues"**.
- When something is wrong, the chip turns into a count — for example **"2 errors · 1 warning"** — coloured by the most severe issue.

Click the chip and the **validation tray** expands above the status bar, listing every issue with its severity. Issues come from two places:

1. **The model validation engine.** Broken dimensions or measures, fact-group faults (a fact table in no fact group or in two, or a fact group whose tables are not joined to each other), failed aggregate builds, refresh failures, schema drift — anything the platform's structural validator has flagged on this model. These are the same alerts you see on the Model Health tab. The tray reads them again as soon as you change a table, a join or a fact group.
2. **Structural checks on the canvas itself.** A multi-table model with no
   declared fact anchor, a table that is joined to nothing, or a missing query
   target gets flagged immediately, while you are still building. A
   single-table model is implicitly fact.

Most issues are clickable: an issue about a dimension or measure opens that object in its panel, and an issue about a table pans the canvas to that table. Fix the problem and the issue disappears from the tray on the next check — no manual refresh needed.

![The canvas bottom band showing the expanded validation tray with one warning issue and the status bar's amber "1 warning" validation chip.](../assets/screencaps/canvas-validation-tray.png)

*Figure 5 — The validation chip reporting a real issue and the expanded tray listing it. Full description: [canvas-validation-tray.txt](../assets/screencaps/canvas-validation-tray.txt).*

---

## Navigating and arranging

The canvas supports:

- **Pan.** Click-and-drag empty canvas to pan. Two-finger trackpad also pans.
- **Zoom.** `Ctrl/Cmd + scroll`, `+` / `-` keys, or the zoom-to-fit and zoom-100% icons in the status bar.
- **Zoom-to-fit.** The zoom-to-fit icon restores the view to "whole model in frame". Helpful after a deep zoom into one node.
- **Arrange.** The layout panel offers three presets with direction and spacing controls, arrangement of the whole model or just a selection, and rerouting of the relationship lines without moving anything.

Table positions, sizes, pins, relationship routes and route locks are saved on the model. Newly added tables are placed automatically once the canvas has measured them; nothing else moves unless you ask for an arrangement.

Layouts are per-model, not per-user — every modeller on the same model sees the same layout. This is a deliberate trade-off: shared layouts make conversations about the model easier ("the customer dim on the top-right"). If two modellers disagree about layout, the last save wins.

Arrangement, pinning, route locking and editing a route by hand are covered in [Arrange the Canvas](arrange-the-canvas.md).

---

## Worked example — first 60 seconds in an unfamiliar model

**Context.** A new modeller has just been added to the `retail_demo` workspace. They have never seen this model before. Here is what the canvas tells them in the first minute:

1. **The status bar** reads "5 tables · 3 joins · 2 aggregates (1 stale) · 1 pocket · health: amber · last saved 2 min ago". So the model is small, someone is actively editing it, and one aggregate is behind.
2. **The fact node** is `orders`. Its Measures strip shows `revenue`, `margin`, `quantity`. Its Dimensions-in-use strip shows `region_code`, `product_id`, `order_date`. No ambiguity about what the model is about.
3. **The date dimension** shows a hierarchy chain `year → quarter → month → day` with counts `5 / 20 / 60 / 1 826`. The model covers five years of daily data.
4. **The orders fact** has two chips — a green `agg · rev_by_region_quarter` and an amber `agg · margin_by_product_month`. The amber one is the stale aggregate the status bar mentioned. Click it → the drawer shows "last built 4 days ago, schedule is daily". Decide: refresh now, or tighten the schedule.
5. **The minimap** shows the whole graph. Four dimensions radiating from one fact. Familiar shape; no surprises.

Under one minute. The modeller has the shape, the coverage, and the one open question (the stale aggregate) without opening a single panel.

---

## Keyboard shortcuts

The Model Builder's plain-digit shortcuts follow the visible mini-tab order:

| Key | Action |
|---|---|
| `Cmd/Ctrl + ?` | Open the keyboard-shortcut help dialog |
| `Cmd/Ctrl + K` | Open the model search |
| `1` | Canvas |
| `2` | Query |
| `3` | KPI Scorecard |
| `4` | Model Health |
| `5` | Analytics |
| `Cmd/Ctrl + Z` | Undo the latest canvas edit |
| `Cmd/Ctrl + Shift + Z` or `Cmd/Ctrl + Y` | Redo the latest canvas edit |
| `+` / `-` | Zoom in or out while Canvas is active |
| `0` | Fit the canvas while Canvas is active |
| `Esc` | Close the active drawer or popover |

Shortcuts pause while focus is in an input, textarea, select, or contenteditable
control, so a digit typed into an editor is never treated as navigation.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Canvas renders empty on a populated model | Browser canvas-layout cache is behind a recent model change | Hard-refresh; layout re-runs once |
| Drag-to-join never lands | Source and target columns have incompatible types | Check types; Tessallite refuses a join where the types would silently cast |
| Stale aggregate chip does not clear after refresh | Frontend cache; the refresh completed on the server | Re-open the model; chip state is recomputed on panel mount |
| Hierarchy overlay missing on a dimension that should have one | Hierarchy not yet configured on the dimension | Open the dimension → add levels → save |
| Minimap viewport rectangle doesn't match view | Very rare; a layout regression | Report it; workaround is to toggle minimap off/on |

---

## Related

- [Arrange the Canvas](arrange-the-canvas.md)
- [Add Tables to a Model](add-tables-to-a-model.md)
- [Define Joins](define-joins.md)
- [Define Dimensions](define-dimensions.md)
- [Configure Aggregates](configure-aggregates.md)
- [Configure Pocket Tables](configure-pocket-tables.md)
- [Measure Query Panel](measure-query-panel.md)

---

← [Table Auto-Analysis](table-auto-analysis.md) | [Home](../index.md) | [Arrange the Canvas →](arrange-the-canvas.md)
