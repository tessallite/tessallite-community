---
title: "Configure Personas"
audience: modeller
area: modelling
updated: 2026-10-24
---

## What a persona is

A **persona** is a named subset of a model. It lists the measures, dimensions, and hierarchies that a given audience is allowed to query, and — optionally — a set of default filters that are merged into every query from that audience.

Row security decides **which rows** a caller sees, by who the caller is. A persona decides **which measures and dimensions** they can ask about, and can limit the rows with its own default filters. Tessallite applies the persona first, then row security. Row security also applies to callers who can use the default model view without a persona.

Use a persona when one model serves several audiences that should see different parts of the catalogue. Typical cases:

- **Finance vs. Ops.** Both share the same fact, but Finance needs the margin and EBITDA measures; Ops needs utilisation and throughput. A Finance persona includes the finance measures; an Ops persona includes the ops ones. Nobody copies the model.
- **External partner feed.** A partner can see shipment counts and dates but not margins, costs, or internal customer names. A `partner` persona strips the sensitive measures and dimensions out of every query.
- **Compliance-sensitive pilot.** A new calculated measure is under legal review. It lives in the model but is gated behind a `legal_review` persona until sign-off. Regular users never see it.

A model can carry any number of personas. Each is independent. They are never ORed together — a caller is tied to at most one persona, which is chosen by **connecting to that persona's virtual catalog**. The gateway emits one catalog per persona named `<tenant>__<project>__<model>__<persona>` alongside the base `<tenant>__<project>__<model>` catalog; a catalog is matched only by this full name or the model id. Each model has a built-in Technical persona with the catalogue `<tenant>__<project>__<model>__technical`. With hidden-field access enabled, its catalogue can include explicitly hidden fields. Access to that catalogue follows the model's persona and audience rules described below. A SQL statement that combines relations from different personas is refused.

An explicitly hidden field is left out of business field lists and `SELECT *`. Only the built-in **Technical** persona with hidden-field access enabled can query a field that is explicitly hidden. This restriction applies to selections, `SUM()` and `WHERE` filters. Automatically hidden join keys remain queryable, and hiding a key column does not hide hierarchy levels built on it. To keep a field from one audience while others still use it, restrict it with a persona allow-list or column-level security instead of hiding it.

---

## A persona is a smaller model

Think of a persona as a smaller copy of the model. It is cut down to what one audience is allowed to see. Nobody actually copies anything. A persona is just a rule. It says which measures, dimensions, and rows count as "the model" for that audience. But everything built from the model treats it that way.

That is the whole idea to hold onto. A persona sees a smaller model. Everything built from the model is built from that smaller model too. This includes a named set, a saved query, and a KPI. It also includes a summary table, a subtotal, a preview, and an export. It even includes the assistant's answers. A rule you set once applies everywhere. There is no second list to keep. There is no way for a report to show what the persona cannot see.

Two consequences follow directly:

- **If it cannot be built from your smaller model, you do not see it.** Say a named set is ranked by a measure you cannot see. You will not be offered that set at all. It is not greyed out. It is simply absent from the list. The same is true of a Named Query or a KPI. It is true of any saved object that reaches outside your allow list.
- **A summary table is only used for you when your security can still be applied to it.** Tessallite may build a KPI value, an aggregate, or a pocket table ahead of time. It serves that to you only when it can still narrow it to your allow list and your row-security rules. When it cannot, Tessallite computes the answer live instead. It never serves you a number that was really built for someone with wider access.

This is why a persona works cleanly with row security and column security. Every derived object in the model follows the same rule. You never have to configure any of them twice. See [Configure Row Security](configure-row-security.md) and [Column-Level Security](column-level-security.md) for the layers that stack under a persona.

---

## The four fields

| Field | Meaning |
|---|---|
| `name` | Human label. Shown in the picker. |
| `description` | Optional free text. Shown as tooltip in the picker. |
| `included_measure_ids` | Allow list of measure IDs. An **empty list means no restriction** — every measure is visible. A non-empty list means **only** those measures are visible. |
| `included_dimension_ids` | Allow list of dimension IDs. Same empty-means-unrestricted rule. |
| `no_measure_access`, `no_dimension_access`, `no_hierarchy_access` | On/off settings, off by default. When one is on, the persona sees **nothing** of that kind and the list for that kind is not read. In the editor these are the tick boxes **No measure permissions**, **No dimension permissions** and **No hierarchy permissions** under each list. |
| `included_hierarchy_ids` | Allow list of hierarchy IDs. Empty means no restriction **only when the dimension list is also empty**. When the dimension list is set and this list is empty, a hierarchy level is visible only if it is backed by an included dimension (see below). |
| `default_filters` | A dictionary of `dimension_id → value` (or `dimension_id → {operator: value}`) **AND-ed into every query**. The caller cannot override these filters. Explicit `@name` keys set model parameter overrides. |
| `audience_roles` | List of role names. A caller whose JWT carries one of these roles sees this persona listed in the picker. An empty list means "available to everyone" **only when the persona does not narrow visibility**. A persona with an allow-list, default filters, or column restrictions **must** name at least one role — saving requires an explicit audience. Personas that show hidden columns always need an explicit role match. |

Empty allow lists are the **default** and the most common setting for personas that exist only to attach default filters. Non-empty lists switch that axis into restrictive mode.

Deleting the last model field on a persona's allow list turns on the matching **No permissions** setting. To grant access again, clear that setting and choose the fields the persona may see.

### Three words for what a persona may see

The same three words are used for measures, dimensions and hierarchies. The examples use dimensions.

| Term | What it means | Example |
|---|---|---|
| **Empty dimension list** | No dimension restriction. The persona sees every dimension of the model. | Persona *Finance* lists three measures and leaves the dimension list empty: Finance can break those measures down by any dimension. |
| **Allowed dimension list** | Only the dimensions named in the list are allowed. Every other dimension is outside the persona's model. | Persona *Partner* lists `region` and `month`: Partner can ask for shipments by region, and a request for shipments by `customer` is refused. |
| **No dimension permissions** | The persona may not see any dimension. It gets totals only: the sum, the largest, the smallest, with nothing to break them down by. | Persona *Board* may see `total_amount` and nothing to group it by. |

**An empty list never means "nothing".** A persona is not given *no dimension permissions* by leaving the list empty, because an empty list is the first row of the table: no restriction. To give *no dimension permissions*, tick **No dimension permissions** under the dimension list. The list is greyed out while the box is ticked.

**Example: a totals-only persona.** Persona *Board* ticks **No dimension permissions** and names the role `board` as its audience.

- `SELECT SUM(total_amount) FROM sales` returns one row: the total.
- `SELECT region, SUM(total_amount) FROM sales GROUP BY region` is refused: `region` is not in Board's model.
- `SELECT SUM(total_amount) FROM sales WHERE region = 'North'` is refused too. A filter on a dimension would show a slice of the data, so a dimension cannot be used in a filter either.
- In Excel and in the field list, Board sees the measures and no dimension to drag onto rows or columns.

The same works for the other two kinds. **No measure permissions** gives a persona that can list members (regions, products) and no figure. **No hierarchy permissions** removes every drill path.

A persona with one of these boxes ticked narrows what people see, so it must name at least one audience role, like a persona with an allow list.

### Each list decides only its own kind of field

The measure list decides measures. The dimension list decides dimensions. One list never removes a field of the other kind.

**Example.** A model has the dimension `merchant` and the measure `merchant_count`, a distinct count of that same column. Persona *Sales* is allowed the measure `amount` and the dimensions `merchant` and `region`. Sales can ask for `amount` by `merchant`. The measure `merchant_count` is outside the persona's measure list, so asking for it is refused, and that is the only thing it changes: `merchant` stays available because the dimension list allows it.

To keep a **column** away from a persona whatever field is built on it, use [column-level security](column-level-security.md). A tag on the column covers every measure and every dimension that reads it.

### Hierarchy and dimension interaction

Dimensions are governance concepts; hierarchies are presentation objects built from dimensions. When a persona restricts the dimension allow list, the dimension list governs hierarchy levels too: with no hierarchy listed, a hierarchy level is visible only when it is backed by an included dimension, and any level backed by an excluded dimension (or by a column that no dimension exposes) is hidden and refused in every position of a query — selected, inside an aggregate or `CASE`, in a filter, or in `ORDER BY`. Listing a hierarchy in the hierarchy allow list grants its levels, except a level backed by an excluded dimension. If all levels of a hierarchy are hidden, the hierarchy itself disappears from the list.

This means you do not need to maintain both dimension and hierarchy allow lists in lockstep. Restricting dimensions cascades into hierarchies naturally. The hierarchy allow list is useful for hiding entire hierarchies that are allowed by their dimensions but should not be shown to the audience, and for granting a hierarchy whose levels are not backed by an included dimension.

Hierarchy members follow the same surface as any other query: when a BI client browses or drills a hierarchy level, the member list it is served is built from the persona's own model query, so it carries the persona's default filters and row-level security and shows only the members that appear in rows that audience is allowed to see.

![The Personas panel showing three personas: Finance, Ops, and Partner, with the Finance row expanded to reveal the three measure allow-list chips and a default filter on fiscal_year.](../assets/screencaps/personas-panel-overview.png)

*Figure 1 — The Personas panel. Each row shows the persona's name, description, and a one-glance summary of its allow lists and default filters. The preview-on-canvas action opens the model canvas with this persona pre-selected as a dimmed overlay.*

Modellers can select **View persona details** in a read-only Builder session
to inspect a persona's saved filters and column restrictions. Editing these
policies requires an editable session.

---

## How the Router applies a persona

Every query first resolves the caller's **effective persona**. In **Model Builder → Personas**, a modeller can turn on **Require a persona to access this model**. When it is on, access is refused for users who match no persona unless they are modellers of that model or hold its built-in Technical persona. When it is off, unmatched users with access to the model can use its default view.

Creating or editing a custom persona turns the setting on. Deleting personas leaves it in effect, even after the last custom persona is deleted. Upgrading turns it on for existing models with custom personas. A modeller can turn it off explicitly, which records an audit event. Changes take effect without deploying the model.

Deleting a persona removes its field limits, default filters and column restrictions from future queries. Affected users can use any other persona they are assigned to. Without an assignment, they get the model's default view when the model allows it, or lose access if the model requires a persona. Modellers and holders of the built-in Technical persona keep the access described above. A connection that explicitly selects the deleted persona must select a current one or reconnect to the model's default catalogue.

When a persona does apply, the gate runs **before** row security and before route selection, using this four-step procedure:

1. **Resolve the persona.** For gateway queries, the catalog name determines the persona. For the Excel plugin, the `persona_id` field in the request body is used. Embedded users always use the persona set in their token. The server determines the effective persona — the client sends a request, but the server decides.
2. **Bind the query to the persona’s fields.** Allow-lists and column restrictions determine which fields are available. The query is refused if a reference cannot bind to those fields. The refusal does not confirm whether a field outside the persona’s scope exists.
3. **Apply the persona’s default filters.** Each filter is matched to its dimension by the dimension's identity in the published model, so a rename does not change it. Every applicable default filter is required. A caller who also filters the same dimension receives only rows that satisfy both filters. If a required default filter cannot be applied, Tessallite refuses the query and asks the caller to contact a modeller.
4. **Proceed to row security.** The persona step does not touch the generated SQL beyond adding filters. Row security then adds its own filter to each table scan in the plan, and the aggregate/pocket fast paths remain available to any candidate that can be proved to carry that filter (see [Configure Row Security](configure-row-security.md), step 4).

The gate runs the same logic for every read path — REST, XMLA, JDBC, Excel plugin, MCP — so swapping tool is not a way around it.

> **Advanced SQL works like any other query.** A subquery, CTE (`WITH ...`), `UNION` or other set operation, window function, or row-level expression such as `SUM(1)`, `CASE` over a field or a `DATE_TRUNC` grouping is bound over the persona's model, exactly like a plain `SELECT`. It is refused only when it names a field the persona does not have (outside its allow lists, or on a column its column restrictions withhold), and it reads only the rows the persona's default filters and row security leave. Example: under a persona whose default filter is `region = 'EMEA'`, `WITH t AS (SELECT region, SUM(revenue) AS r FROM sales GROUP BY region) SELECT * FROM t` returns the EMEA row only. If Tessallite cannot build the persona's model under a statement, the statement is refused rather than run without the persona's row scope. Source-specific functions (for example `pg_sleep` or `query_to_xml`) are refused for every caller while the system setting **Standard SQL functions only** is on (see [System Configuration](../system-admin/system-configuration.md#standard-sql-functions-only)).

> **Tip — hidden columns vs persona allow-lists.** A measure marked **hidden** (`is_hidden`) can be queried only through the built-in Technical persona with hidden-field access enabled. To stop only a Sales persona from reading cost, put the measure on a persona allow-list (or restrict its column with a data tag). Then both `SELECT fee_amount` and `SELECT SUM(fee_amount)` return `OBJECT_NOT_AVAILABLE`. See [Column-Level Security](column-level-security.md).

---

## Default filters

`default_filters` is a small dictionary keyed by dimension ID. Each value is either:

- A **scalar**, e.g. `2026`, which is converted to `dim = 2026`.
- A **list**, e.g. `["EMEA", "APAC"]`, which is converted to `dim IN (...)`.
- A **dict** with a single operator key, e.g. `{"gte": 100}`, which is converted to `dim >= 100`. Supported operators: `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `between`, `like`, `not_like`, `is_null`, `is_not_null`. The list operators use a list value in the dict form — `{"not_in": ["EMEA", "APAC"]}` is converted to `dim NOT IN (...)`. (A bare list is shorthand for `in`; `not_in` must use the dict form so the operator is preserved.)

In the editor, enter text as displayed, including leading zeros or spaces. Use JSON value to enter a number, boolean or null. The editor keeps large integers such as 9007199254740993 exact. In list parameters, numbers reopen as numbers, including after a snapshot import. Reports match 1.0 and 1 to distinct text members. Exponent notation may look different on reopening. For example, 1e16 selects the text member 1e+16, while the integer 10000000000000000 selects 10000000000000000. It refuses decimals that would change when saved, such as 9007199254740993.0. Enter list members and the two bounds for a between filter as JSON arrays. Explicit @name keys in Advanced JSON target model parameters.

Conflict rule: if the caller's query already has any filter on the same dimension, the persona's default is **still applied**. Both filters AND together. The user's filter cannot override or drop the persona's mandatory scope.

Invalid default filters refuse the query with a readable error until the definition is corrected. A `between` filter needs exactly two bounds. An invalid filter is never silently omitted from the persona's row scope.

A persona's default filter limits the rows even when its dimension is outside the persona's allow list. The filter follows the same dimension ID through a rename. Tessallite blocks deleting that dimension, including through a date hierarchy or calendar undo, until a modeller updates the persona. Deploy and revert require the selected definition to contain each filtered dimension ID. They also refuse a row-security rule, enabled or disabled, whose dimension path cannot resolve in that definition. If a live filter's dimension is missing from the published model, affected queries are refused until the modeller repairs the filter. Deleting a generated hierarchy keeps its calendar alias and join if a dimension or measure still uses a column on that alias.

### Rows that follow the person, rows that follow the persona

Two things can hide rows, and each looks at something different:

- A **row security rule** looks at the **person**: their roles and groups.
- A **default filter** belongs to the **persona**: it works for everyone who uses that persona.

**Example.** A toy shop sells in the North and in the South. Mia works in the North and has the role `north_team`. Omar is the administrator and does not have that role.

| What is set up | Mia sees | Omar sees when he chooses the *North* persona |
|---|---|---|
| Only a row rule: the role `north_team` sees North rows | North | North **and** South, because the rule looks for a role that Omar does not have |
| Only a default filter on the *North* persona: region is North | North, when she uses the *North* persona | North |
| Both | North, whichever persona she uses | North |

So, if the persona's name promises "North only", give the persona a default filter. Do not rely on a row rule alone. Use a row rule as well when a person must never see the other rows, whichever persona they use.

**When the model has several fact groups**, choose a field that every fact group can reach. Say that the shop has *Sales* and *Budgets*, and both are joined to one *Region* table. A filter on that table's region works for both. A filter on a region column that only *Sales* has does not: Tessallite cannot apply it to a question about budgets, so it refuses the question rather than show rows that should be hidden.

---

## Canvas preview overlay

The Model Builder header has a **View as** button (the eye icon); click it to open the persona list. It applies to every tab; on the canvas, selecting a persona:

- Dims every table whose measures, dimensions, or hierarchies all fall **outside** that persona's allow lists. Dimmed tables render at 35% opacity in greyscale.
- Dashes every join whose endpoints include a dimmed table.
- Suppresses clicks on dimmed tables and edges. The preview is read-only — the canvas does not change what the model **is**, only what the selected audience would see.

The overlay is the single best way to catch mistakes before publishing. Select each persona in turn and scan for "I didn't mean to hide that".

![The canvas in persona-preview mode for the Partner persona. Fact and dim tables that survive the Partner allow list render in colour; the internal Customer table, the Cost fact, and three dim tables are greyed out.](../assets/screencaps/persona-preview-canvas.png)

*Figure 2 — Persona overlay on the canvas. Dimmed tables and dashed joins show exactly what the selected audience cannot reach.*

---

## Audience roles and persona assignment

The `audience_roles` field on a persona controls which users are **assigned** to it. A user is assigned to a persona when their role appears in the persona's `audience_roles` list. An empty list means available to everyone **only when the persona does not narrow visibility**. A narrowing persona (allow-list, default filters, or column restrictions) with an empty audience is refused at save.

**Technical persona.** Only the built-in Technical persona can include hidden fields. Assignment requires an explicit role in its `audience_roles` list. An empty audience list assigns it to nobody. A modeller of the model may select it.

If hidden-field access was disabled for the Technical persona, it stays disabled after an upgrade. To restore it, open the Technical persona in an editable Model Builder session and select **Enable hidden-field access**. The change takes effect immediately for users who can use that persona.

Audience roles tell Tessallite which persona applies. Privileged persona
choice, inspection of saved policies and model editing require verified
grants. See
[where privileges come from](configure-row-security.md#where-privileges-come-from)
for the distinction between grants and role labels.

### The technical persona and the `model_technical` role

Every model carries a seeded **Technical** persona that exposes every column, including hidden ones. It is gated behind the audience role `model_technical`:

- **Modellers of the model** can pick the Technical persona. Tenant administrators on models that allow unmatched viewers can also pick it.
- To give a regular user (for example a data engineer) the technical view, grant them the `model_technical` role: in **Tenant Admin → Users**, set the user's role to `model_technical`, or — for SSO — map one of their IdP groups to `model_technical` in **Group Mappings**. A user with this role gets the Technical persona by default on every model and can select a narrower one.
- The `model_technical` role grants no project permissions by itself. The user still needs a project access binding (viewer, modeler, or admin) to read or edit anything, exactly like a `member`.
- A workspace `model_technical` mapping and a project role mapping apply at
  different scopes. Check both the account's workspace role and the binding
  on the model's project when troubleshooting persona access.

A tenant administrator can also give a persona to named users in **Tenant Admin → Users**, whatever their role. See [Giving personas to a user](../admin/manage-users.md#giving-personas-to-a-user).

How persona assignment affects what happens when a user queries:

| Situation | What happens |
|---|---|
| User is assigned to **one** persona | That persona is applied automatically — no selection needed. Selecting a different persona is not allowed. |
| User is assigned to **more than one** persona | The user must select one. Queries without a selection are not allowed. |
| User is **not assigned** to any persona | Access is refused when the model requires a persona. Otherwise the default model view is available. |
| **Tenant admin** | On a model that requires a persona, the audience rules apply unless the administrator has a modeller binding for the model. On other models, the default model view and optional persona selection are available. |
| **Modeller** (an admin or modeler access binding on the model's project or on the model) | The model's Technical persona is applied automatically, so every column is available, including hidden ones. The modeller may select another persona to check what its audience sees. |
| **Technical persona holder** | That persona is applied automatically. The user may select another persona of the model, for example to test what its audience sees. A persona that skips row security needs its own assignment. If a modeller gave the Technical persona its own limits, only assigned personas can be selected. |
| **Embedded user** with a persona set in the token | That persona is always applied. No other persona can be selected. |

The Query Panel, Measure Query Panel, and Excel plugin each show a **Persona** picker that lists the personas the user is assigned to. When only one is assigned, it is pre-selected.

External BI clients (Excel, Power BI, Tableau) pick a persona by **connecting to its virtual catalog** — the XMLA catalog list includes one entry per persona (`<tenant>__<project>__<model>__<persona>`) alongside the base `<tenant>__<project>__<model>` catalog.

The `audience_roles` list **does not grant project access**. A user still needs to be a member of the project to read the model. Persona assignment only controls which slice of the model catalogue the user sees.

---

## Worked example — Finance, Ops, Partner

**Context.** One wholesale-orders model serves three audiences: the internal Finance team needs margin measures and access to every dimension; the internal Ops team needs utilisation and lead-time measures plus the operational dimensions; the external Partner integration can see shipment counts and dates but none of the cost or customer-identity columns.

**Steps.**

1. Open the model in **Model Builder** → **Personas**.
2. Click **New**. Fill in:
   - **Name:** `Finance`
   - **Description:** `Margin, EBITDA, cost variance — full dimension catalogue.`
   - **Measure allow list:** select `revenue`, `cost`, `margin`, `ebitda`.
   - **Dimension allow list:** leave empty (everything visible).
   - **Default filters:** choose `fiscal_year` with the value `2026` to scope to the current year by default.
   - **Audience roles:** add `finance_analyst`.
3. Repeat for `Ops` — measures `utilisation`, `throughput`, `lead_time_days`; dimension list empty; audience `ops_manager`.
4. Repeat for `Partner` — measures `shipments_count`, `delivered_on_time_pct`; dimension allow list excludes `customer.internal_id`, `customer.credit_score`, and the margin-only dimensions; no default filter; audience `partner_integration`.
5. Select each persona from the **View as** button in the header and confirm that only the intended tables stay in colour.
6. Issue a test query from the Query Panel as a `partner_integration` user — the Persona picker should show `Partner`, and any attempt to reference a blocked measure should return a 403 `OBJECT_NOT_AVAILABLE`.

---

## Interaction with row security

When both layers are configured:

1. **The query binds to the persona’s fields.** Tessallite refuses a reference that is unavailable in that scope.
2. **Persona default filters are added.** These become part of the user's WHERE.
3. **Row security adds its filter to every table scan.** It is added inside each scan, not as an outer wrapper around the finished query, so it always applies before any `LIMIT`. It intersects with the persona defaults — the caller sees rows that satisfy **both**.
4. **Fast paths still run, but under proof.** A persona that only trims the catalogue and adds a default filter leaves aggregates and pockets fully available. When a row-security rule fires, they are not switched off either — each candidate has to prove it can carry the same filter the source scan would carry (see [Configure Row Security](configure-row-security.md), step 4). One that can is used with the filter injected; one that cannot falls back to source.

In practice: personas are cheap, row security is stricter. Use a persona first to trim the catalogue; add row security only when row-level filtering is also needed — and expect a filtered audience to lose the fast path whenever the security column is not materialised in the aggregate's grain or the pocket's copy.

### Bypass row security

A persona carries a **Bypass row security** flag. When enabled:

- Queries that use this persona skip row-security filtering. The persona’s default filters and column restrictions still apply.
- The allow list and audience-role gating **still run**. Per-connection binding still applies.
- Aggregate and pocket routes still have to satisfy the query and preserve its result. A bypassed row rule does not have to be applied to the stored rows.
- Tessallite records row-security bypass use in the audit log.

Use this only for internal dashboards that are already scoped through persona allow lists and that need the performance of the aggregate/pocket layer. A red warning appears in the editor while bypass is on, and saving with bypass newly enabled requires an explicit confirmation.

Keep portal audiences off personas that bypass row security when customers
should see filtered rows. See [how a signed embed token affects row security](configure-row-security.md#how-a-signed-embed-token-affects-row-security)
for the separate coverage exemption.

### Model aggregates and pockets

Aggregates and pockets belong to the model. Deleting a persona does not delete these model objects or require you to remove them first. Each query still applies its current persona, default filters and row-security rules, and uses an aggregate or pocket only when it can answer that governed query correctly.

---

See [Known limitations: Personas](../concepts/known-limitations.md#personas) for the current constraints.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Persona picker is empty for a user who should see one | JWT has no role in the persona's `audience_roles` | Add the role, or edit the persona's audience list. For the Technical persona an empty audience list assigns nobody — add an explicit role |
| Advanced SQL returns `OBJECT_NOT_AVAILABLE` | The statement names a field outside the persona's allow lists, or one whose column the persona's column restrictions withhold | Use a field the persona has, or run the query under a persona that includes it |
| Regular user cannot reach the technical persona | The user does not carry the `model_technical` role | Set the user's role to `model_technical` in user management (or via an SSO group mapping) |
| Query returns `OBJECT_NOT_AVAILABLE` unexpectedly | A measure/dimension is not in the allow list, or a column restriction blocks it | Add the object's ID to the list, or remove the list to make that axis unrestricted |
| Default filter does not fire / user cannot override it | Persona defaults are mandatory AND | Expected — remove or change the persona default, not the user's slicer |
| 403 `You are not assigned to this persona` | The caller chose a persona that is not theirs to use: one assigned to other roles, one that widens access without an explicit audience role, one of another model, or one that does not exist. All of these get the same answer, so the reply never tells which persona ids exist | Choose one of the caller's own personas, or add the caller's role to the persona's `audience_roles` |
| 404 `PERSONA_NOT_FOUND` on every query | A modeller or administrator, who may choose any persona of the model, sent a `persona_id` that belongs to another model, or the persona was deleted | Check the ID; the router checks `persona.model_id == request.model_id` |
| Persona catalog missing from Excel's database list | Caller's JWT roles do not intersect the persona's `audience_roles`, and the caller has no entitlement to select that persona | Add the caller's role to `audience_roles`, or grant a modeller binding if the caller should manage this model |
| Canvas preview shows every table dimmed | The persona's allow lists are non-empty but the model's measure/dim IDs do not match | Re-select measures and dimensions from the canvas-side picker; IDs changed |

---

## Related

- [Configure row security](configure-row-security.md)
- [Define dimensions](define-dimensions.md)
- [Define measures](define-measures.md)
- [Measure query panel](measure-query-panel.md)

---

← [Column-Level Security](column-level-security.md) | [Home](../index.md) | [Parameterized Filters →](parameterized-filters.md)
