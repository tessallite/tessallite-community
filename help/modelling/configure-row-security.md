---
title: "Configure Row Security"
audience: modeller
area: modelling
updated: 2026-06-21
---

## Why row security matters

The most dangerous numbers in a business are the ones the wrong person sees. A regional sales manager seeing another region's revenue is a compliance incident. A customer-success account manager seeing a colleague's accounts is an HR incident. A "self-service" dashboard that shows every user every other user's data — even once — can cost a contract.

Traditional BI tools solve this by copying the model per audience. Finance gets one cube. Sales Europe gets another. Sales APAC gets a third. Every rename, every new measure, every join change has to be repeated across each copy, and drift between copies is the norm. One model a quarter gets out of step and a region sees something it should not.

**Row security in Tessallite** keeps a single model and filters it at query time per caller. One model, many audiences. The Query Router enforces the filter before any row crosses the network. The filter applies to every read path — JDBC for Tableau, XMLA for Excel, REST for a notebook, MCP for an agent — and cannot be bypassed by switching tool.

This page explains how to write and combine row-security rules, how they affect queries, and which rules and query shapes Tessallite supports. Editing rules requires modeller access and an editable model session.

---

## When to use row security

The typical cases:

- **Regional sales model shared by regional managers.** Each manager sees only their region.
- **Customer-success model where every account-manager sees their assigned accounts.** Needs per-user scoping, not per-role scoping.
- **Self-service model where the caller should only see rows tagged with their own user identity.** Typical for a HR/performance or personal-finance model.
- **Multi-tenant model inside one workspace**, where the "tenant" is a column on the fact table and the user is a member of exactly one tenant.

When **not** to use row security:

- When two audiences need two genuinely different models (different facts, different grain, different semantics). Copy the model.
- When the visibility rule is based on measure value, not dimension (for example, "hide rows whose revenue is below $X"). Row security filters on dimensions, not on computed values. Use a separate model if the audiences need different data.
- When the rule is time-varying and changes every query (for example, "only rows older than 30 days"). Row security rules are static predicates; time-relative behaviour lives in the calendar/time-intelligence layer, not the security layer.

![The Row Security panel showing four rules of mixed types, the Simulate-as-user entry point, and a chip row summarising which dimensions are protected.](../assets/screencaps/row-security-panel-overview.png)

*Figure 1 — The Row Security panel. Rules are listed top-down; enabled rules are green-ringed; the protected-dimensions chip row gives the modeller a one-glance audit of what is and is not covered. Full description: [row-security-panel-overview.txt](../assets/screencaps/row-security-panel-overview.txt).*

---

## A rule follows the person, not the persona

A row rule looks at who is asking: their roles and groups. It does not look at which persona they chose. If an administrator chooses a persona called *North* but does not have the role that the rule names, the rule does not hide any rows from them.

To make a persona show fewer rows to everyone who uses it, give the persona its own default filter. The toy shop example in [Configure personas](configure-personas.md#rows-that-follow-the-person-rows-that-follow-the-persona) shows both side by side.

---

## The two rule shapes

A rule is one of two shapes. A model can mix shapes freely. Rules that match the same set of roles or attribute values combine with **AND**. Grants for different sets of matched values combine with **OR**. Wildcard `*` rules and mapping-table rules further narrow the result with **AND**.

### 1. Role predicate

A rule authored in a small restricted DSL, scoped to one or more named roles. Use this when the visibility rule is **the same for everyone in a role**.

| Field | Meaning |
|---|---|
| `name` | Human label for the rule. |
| `dimension_path` | The name of the model dimension selected in **Dimension**, for example `region_code`. |
| `rule_type` | `role_predicate`. |
| `predicate_expression` | A DSL string, e.g. `dimension_equals('region_code', 'EMEA')`. |
| `applies_to_roles` | Values to match against the rule's selected source. Match a role, a directory group, a SAML claim or an OIDC scope. Use `*` for a rule that applies to everyone. |
| `is_enabled` | On/off switch. Disabled rules are ignored at query time; they are not deleted. |

The DSL is deliberately tiny so every rule can be reasoned about without running it. Supported forms:

| Form | Meaning | Example |
|---|---|---|
| `dimension_equals(path, value)` | Equality against one dimension column. | `dimension_equals('region_code', 'EMEA')` |
| `in(path, v1, v2, …)` | Set membership on one dimension column. | `in('region_code', 'EMEA', 'APAC')` |
| `and(expr1, expr2, …)` | All children must hold. | `and(in('region_code', 'EMEA', 'APAC'), not(dimension_equals('region_code', 'RESTRICTED')))` |
| `or(expr1, expr2, …)` | Any child must hold. | `or(dimension_equals('region_code', 'EMEA'), dimension_equals('region_code', 'APAC'))` |
| `not(expr)` | Negation. | `not(dimension_equals('region_code', 'RESTRICTED'))` |

Existing rules using `dimension_in(...)` remain supported. Use `in(...)` when writing new rules. Tessallite rejects unsupported expressions at save time with a validation error.

String literals are single-quoted. Escape a single quote by doubling it (`'O''Brien'`).

When you create a role predicate, edit its dimension or expression, or re-enable it, its values must fit the column type in the deployed model. For a model that has no deployment, the rule is checked against the draft. A rejected edit leaves the existing rule in place.

![The Row Security Rule dialog in create mode, showing the shape-adaptive form with a dimension dropdown selector, the DSL editor, and the applies-to-roles text input.](../assets/screencaps/row-security-rule-drawer.png)

*Figure 2 — Authoring a role predicate. The **Dimension** dropdown lists the model's dimensions. Use the selected dimension's name in the predicate, for example `region_code`. The predicate expression field is a multi-line text area where you write the DSL expression; a helper hint below the field reminds you of the supported forms. The applies-to-roles field accepts a comma-separated list of role names. When the rule type is changed to `user_mapping`, the form adapts to show a mapping-table dropdown (populated from the model's tables) and column-name fields instead. Full description: [row-security-rule-drawer.txt](../assets/screencaps/row-security-rule-drawer.txt).*

### 2. User mapping

A rule backed by a mapping table in the same model. Use this when **the visibility rule is per user and the allowed values are stored as data**.

| Field | Meaning |
|---|---|
| `name` | Human label for the rule. |
| `dimension_path` | The model dimension the rule filters on. |
| `rule_type` | `user_mapping`. |
| `mapping_table_id` | A `ModelTable` in the same model holding `(user_identity, allowed_value)` rows. |
| `mapping_user_column` | Physical column on the mapping table that stores the user identity. |
| `mapping_value_column` | Physical column on the mapping table that stores the allowed dimension value. |
| `is_enabled` | On/off switch. |

Cross-model mapping tables are rejected at save time — a rule on model A cannot draw allowed values from a table that belongs to model B. This prevents accidental cross-tenant leaks.

A user with **multiple rows** in the mapping table — for example, an account manager mapped to three accounts — sees the **union** of those values. No additional configuration is needed.

The mapping table is just another model table, and it must belong to the same model as the rule. It can live in the same schema as the facts, or in a separate "security" schema, as long as that schema sits on the same data source as the facts it protects.

It cannot usefully live on a genuinely different data source. A model can be built by joining more than one source together — for example, a PostgreSQL source joined to a BigQuery source — and the rule form lets you pick a mapping table from any source in the model when you save the rule. But the moment a query actually needs that rule, Tessallite checks whether the mapping table and the fact table it filters share a source. If they do not, the query is refused with a clear error rather than silently joining rows across two different databases. Keep the mapping table on the same source as the fact table it protects.

---

## How the Query Router applies rules at runtime

On a model with several fact groups, each query uses its persona and fact-group
model. A rule contributes its dimension filter only where that dimension
binds. A shared dimension's rule applies to every group that can bind it.
Each composite operand uses its own group's rules. Tessallite refuses
queries when policy references are unknown or inconsistent. If the selected
fact group has enabled named rules and an ordinary caller matches none of them,
the query returns no rows.

For every read query, the Query Router runs the same four-step procedure:

1. **Resolve the caller.** Tessallite uses the authenticated identity for user mappings and the session's roles, groups and claims to match role predicates. For an embed session it uses the embed identity and the signed row-security subject.
2. **Compile every matching enabled rule for the selected fact-group model.** Compare each role predicate's values with the caller's configured attribute for that rule. A wildcard applies to everyone. A user mapping rule looks up the caller's identity.
3. **Constrain every table scan.** If at least one rule compiled, the Query Router adds the combined predicate to the `WHERE` of *every* SELECT that reads a physical table — not as an outer wrapper around the whole query, but inside each scan. That includes each branch of a `UNION` / `EXCEPT` / `INTERSECT`, scalar subqueries, subquery-first `FROM` clauses, and the bodies of CTEs. Two consequences matter:

   - Because the filter lives in the *same* SELECT as each scan, it always applies **before any `LIMIT`**. So `LIMIT 100` returns up to 100 *allowed* rows — never the first 100 physical rows that are then filtered down to far fewer (or none).
   - The combined predicate is `AND(each wildcard, OR(named grants), each mapping)`. Rules with the same attribute source, claim name where applicable, and matched values form one grant. A directory group and a claim with the same label form independent grants. Each rule value must fit the declared type of its source column, including the range of whole-number columns.

   A query whose shape the Router cannot prove it has fully constrained — one it cannot parse, or whose scopes it cannot resolve — is **rejected** with a `403` and the error code `row_security_unsupported_shape`, rather than being run unfiltered. Rewriting it as a plain SELECT (or a UNION of plain SELECTs) over the model resolves it. This fail-closed stance is the whole point: an unconstrainable query is refused, never leaked.

4. **Use a fast path only when it can be proved safe.** Tessallite keeps pre-computed copies of your data — aggregates and pocket tables — to answer common questions quickly. When a row-security rule fires, the Router does not simply skip them, and it does not simply trust them either. It asks one question per candidate: *can this shortcut carry the exact same filter the source scan would carry?*

   - An **aggregate** passes only when every column the security rule filters on is one of the columns that aggregate is grouped by. If the aggregate was pre-summarised in a way that threw the security column away, there is no honest way to filter it, so it is rejected.
   - A **pocket table** passes only when it is a straight copy of the rows (a `SELECT *`-style copy, optionally with its own WHERE filter — no joins, no grouping, no picked column list, no row limit) *and* Tessallite's own record of what that copy physically contains shows the security column is really there, spelled exactly the same way. That record is written every time the pocket is rebuilt, by reading the built table back from the database — it is never guessed from the model's design. A pocket copies only the columns its build made visible, so a hidden or joined-in security column can be genuinely missing from a perfectly valid pocket.

   When a candidate passes, the identical filter is added to each scan of that pre-computed table, so it is narrowed exactly as the source would have been — filtering only ever removes rows, never adds them. When a candidate cannot be proved, the query falls back to the source. **The proof is re-checked one more time, against a fresh read, in the instant before the table is scanned**, so a rebuild that lands mid-request is refused rather than served. Nothing unproved is ever read: this is a correctness guarantee first and a performance feature second.

---

## Where privileges come from

For signed-in users, administrative permissions and privileged access to the
model catalogue and persona picker come from grants Tessallite verifies. For
example, a tenant administrator's account carries a workspace grant, while a
modeller's access to a model comes from an `admin` or `modeler` binding on the
project or model. A role name in an embed token, a directory group claim, or a
role typed into **Simulate as user** can match rules written for those values.
Those labels cannot create an administrator grant or a modeller binding.

At sign-in, an administrator-configured [SSO group mapping](../admin/group-mappings.md)
turns a matching directory group into a workspace role or a saved project
binding. If a new account has no matching workspace mapping, just-in-time
(JIT) provisioning saves the configured default on the account. The normal
fallback is the `viewer` audience role. The old workspace default `modeler`
is saved as `member`, which gives no modeller access. To grant modelling
access, assign a project binding or map a directory group to `modeler` on the
intended project.

## How a signed embed token affects row security

A tenant or system administrator sets the row-security subject when issuing
an embed token. A rule matches the signed subject's `rls.role`, `rls.groups` or
`rls.claims` according to the rule's configured source. The token's signed
capabilities, project and model scope, and persona lock still govern what the
embedded session can access.

When the query's fact group has enabled named rules and none matches,
Tessallite applies `0 = 1`, which returns zero rows. A wildcard or user
mapping alone does not satisfy named-rule coverage. The coverage check exempts
verified tenant or system administrators and trusted internal service grants
for that purpose. A project modeller binding alone does not exempt a user.

An administrator-issued, signed embed token has the same exemption from that
coverage check if its signed `rls.role` is `tenant_admin`, `modeler` or
`system_admin`. When named rules require a match, the query returns zero
rows if no applicable named rule matches any signed role, group or claim and
the signed role does not qualify for the exemption. The exemption only skips
this coverage check. Matching row rules, wildcard rules, user mappings and
persona filters still apply.

Persona assignment uses the signed role independently of the coverage check.
If the token omits `persona_id`, Tessallite can assign a persona whose
audience includes that role. For example, `rls.role=modeler` can match a
persona that bypasses row security or includes hidden columns. When issuing a
customer portal token, set `persona_id` explicitly to the intended model
persona. Choose a persona other than the built-in **Technical** persona and keep
**Skip all enabled row-security rules** off. Sign the role,
groups or claims that match the customer's intended row rules.

---

## An empty result is a valid answer, not an error

Row security is a filter condition on every governed query. It is not a
gatekeeper that runs before the query and refuses it; it is part of the query
that runs. So when a caller's rules match no rows, the query succeeds and
returns nothing — exactly as `WHERE region_code = 'FR'` returns nothing in a
dataset that holds no French rows.

Excel shows an empty PivotTable, Power BI shows an empty visual, and JDBC
receives zero detail rows. A count over those rows is 0.

The pivot results header and assistant answers show **Narrowed by row
security** when a policy applies. REST answers from `/api/v1/execute` and
`/api/v1/headless/query` carry `narrowed_by_row_security: true`, including
when the policy denies every row. This describes the caller's access and
keeps the existence of rows outside that access private. When the caller must
match a named rule and none matches, the pivot shows a permissions warning and
suppresses the results. Excel cells and JDBC results carry no marker.

The practical consequence is that an empty result is not self-explaining. When a
user reports that a report went empty, or that a figure they expect is showing
0, check these in order:

1. **Which rules compiled for that person.** Open **Simulate as user** with
   their preview identity and the roles, groups or claims the rules use. A
   deny-all compiled string (`0 = 1`) can mean the subject matched no named
   rule and received no coverage exemption.
2. **Whether the rule matches the intended value.** Compare `applies_to_roles`
   with the attribute the rule uses. For an embed session, check what the
   administrator signed into `rls`.
3. **Whether their mapping row exists.** A `user_mapping` rule with no row for
   that user allows nothing.
4. **Whether the rule is narrower than intended.** Rules for the same matching
   value intersect, as do wildcard and mapping rules. Two rules that each look
   permissive can combine into a filter that matches no rows.
5. **Whether the data really has rows for their scope.** Run the Simulate probe
   query as a tenant administrator (`SELECT <security_column>, COUNT(*) FROM
   <model> GROUP BY <security_column>`). If the caller's allowed value is absent
   from that breakdown, the rule is right and the data is empty.

The first four checks help you verify the policy and its inputs. The last
check tells you whether the source has rows for that scope.

---

## Preview compiled policy

Open **Simulate as user** in the Row Security panel. Enter an email and the
roles you want to test. Fill in groups or claims when the model's rules use
them, then click **Preview model-wide policies**. This preview checks the
editor's policies across the model. An individual query applies the rules
for its own fact group. Typing `tenant_admin` can match a rule targeting
that name, but cannot reproduce a verified administrator's coverage exemption.

Select **Use my signed-in session** to preview the rules for your own verified
identity, session roles, groups and claims. This includes any coverage
exemption your signed-in account qualifies for. The dialog hides the
hypothetical inputs in this mode. If the preview shows a source warning, check
which source syntax it used. An executed query uses its own resolved source.

A tenant or system administrator can enter a **Probe query** and click
**Run governed probe** against the published model. The probe shows the rows
and policy from the same governed execution. With **Use my signed-in session**
selected, it runs as the signed-in account. In hypothetical mode it uses the
entered subject. Other modellers can use the compiled preview. The query field
and the **Run governed probe** button are available only to administrators.

An empty predicate means no filter applies in the preview. A deny-all result
means the selected subject matched no grant and the policy hides every row.

![The Simulate-as-user drawer showing one compiled predicate string and, when a probe query was supplied, the rows that principal would see.](../assets/screencaps/row-security-simulate-drawer.png)

*Figure 3 — Preview the row filter and use a probe to check the returned rows. Full description: [row-security-simulate-drawer.txt](../assets/screencaps/row-security-simulate-drawer.txt).*

The compiled string is a policy check. The probe table is the row proof. Review both after every rule change — named grants OR, so two rules that look like they tighten can instead widen a multi-role caller.

---

## Everything built from the model inherits this filter

Row security does not just change what a plain query returns. It changes the model itself, for that caller. Think of it as a smaller model, built just for them.

Everything else comes from that smaller model too. This includes a named set, a saved Named Query, and a KPI. It also includes a summary table, a subtotal, a preview, and an export. It even includes an answer from the assistant. None of them can reach around it.

Set the rule once, here. It reaches every one of those automatically. There is no second list of "who can see what" to keep in step with this one.

What that means in practice:

- **Named sets and Named Lists.** Say a set ranks members by a measure you cannot see. You will not be offered that set at all. If a set or list cannot be built from your smaller model, it will not appear in the picker. It is not greyed out. It is simply not there.
- **Named Queries.** A Named Query keeps a stored copy of its answer. Tessallite uses that stored copy only when your row security can still be applied to it. Say the stored copy is missing the column your rule filters on. Then Tessallite runs the question live instead. It runs straight from the model as you see it, with the same filter. It never reads the stored copy unfiltered.
- **KPIs, aggregates, and other summary tables.** A summary table answers you only when your row security can still be applied to it. When it cannot, Tessallite computes the answer live instead. It will never hand you a number that was built for a wider audience.
- **Subtotals and grand totals.** A subtotal is a total taken over your filtered model. It is never a total taken over the unfiltered source with a filter added afterward.
- **Previews and exports.** A table preview, a drill-through, and a CSV or Excel export all read through the same filtered model. None of them reads the source table directly and applies the filter afterward.
- **The assistant.** The conversational agent is grounded on your model too. It is never told about a row, a measure, or a slice you could not query yourself. So it cannot describe, summarise, or chart something you are not allowed to see.

This is why one rule is enough. A derived answer can only reach what your own queries reach. It is always built on top of those queries.

### What the assistant is told about your values

To write a filter that matches your data, the assistant is given the list of values of each small dimension. With the list of country codes it filters on `GB`, not on `UK`. The lists come from statistics of the whole source table.

- **A dimension with a rule gives no values.** If a row security rule or a persona default filter is declared on a dimension, the assistant is given none of its values. A dimension that carries a data tag gives none either.
- **Put a rule on every dimension whose values must stay hidden.** Do not rely on the link between tables. Say a rule on `region` hides the rows of other regions, and the `branch` table belongs to a region. The branch names are still listed to the assistant, because no rule is declared on `branch`. Declare a rule on `branch` too, or tag its column.
- **A wider filter never returns more rows.** Whatever filter the assistant writes, the query returns only the rows the person asking may see.

---

## Worked example — a two-region model

One Orders model contains EMEA and APAC orders. A regional manager and a customer
portal both need the EMEA view. In this example the model has no other row
rules. The portal persona uses row security, excludes hidden columns and has
no default filters.

**Steps.**

1. Open the model in **Model Builder** → **Row Security**.
2. Click **New rule** and fill in the form.
   - **Name:** `EMEA portal scope`
   - **Rule type:** **Role predicate** (`role_predicate`).
   - **Dimension:** select the region code dimension.
   - **Predicate:** `dimension_equals('region_code', 'EMEA')`
   - **Attribute source:** **JWT role** (`jwt_role`).
   - Type `portal_emea` into **Applies to roles**.
   - **Enabled:** on.
3. Click **Create**. The saved value appears as a chip in the rule summary.
   Add a second rule with the same EMEA filter. Select **IdP group**
   (`idp_group`) as its **Attribute source** and type `EMEA-Sales-Managers`
   into **Applies to roles**. Publish the model with both rules.
4. Give the regional manager project access and verify their SSO session
   carries that directory group. In **Simulate as user**, enter the manager's
   email and group. The preview limits the query to EMEA.
5. Issue a customer portal token as a tenant administrator. Scope it to Orders,
   set `persona_id` to the verified portal persona and grant the query
   capability. Set `rls.role` to `portal_emea` and query Orders through the portal.
   For the unmatched case, issue a separate token with the same scope and
   `rls.role` set to `portal_guest`. Omit `rls.groups` and `rls.claims`
   from both token requests.

| Caller | Rows from Orders |
|---|---|
| Regional manager in `EMEA-Sales-Managers` | EMEA orders only |
| Customer portal token with signed `portal_emea` | EMEA orders only |
| Customer portal token with signed `portal_guest` | Zero rows because no named rule matches |
| Tenant administrator with no matching role, group or claim, using **Use my signed-in session** and a probe | EMEA and APAC orders because the account is exempt from the coverage check |
| Tenant administrator in `EMEA-Sales-Managers`, using **Use my signed-in session** and a probe | EMEA orders only because the group rule still applies |

If an administrator instead signs `rls.role` as `modeler`, the customer portal
token in this example would return both regions within its signed model and
persona scope. Use the matching regional role for the portal.

---

## Row-security limits

- **One dimension per rule.** Choose a model dimension, such as `region_code`. Use separate rules for different dimensions. Role predicates use the supported rule functions above and fixed values, so they cannot express measures or rolling date rules.
- **Rule values must fit the security column.** Use its declared type, precision and range. Sync the table's columns if the required precision or scale is missing. PostgreSQL `money` uses the server's rounding rules, so use a numeric column for an exact security key.
- **Mapping tables must share the protected source.** Register the mapping table on the same model and keep it on the source of the fact table it protects. Queries using a user mapping run on that source.
- **The query must be safe to filter.** The security dimension must bind wherever the policy applies. Tessallite refuses a query it cannot safely constrain. A plain SELECT over the model is a way to check the rule.
- **Acceleration needs the security columns.** An aggregate needs them in its grouping and a pocket needs them in its stored rows. A decimal or floating-point security column also requires the copy to be on the same connection. Tessallite uses the source when an accelerated route cannot apply the filter correctly.
- **Audience values must match the signed-in session or signed embed token.** Use **Simulate as user** to check the values. When named rules require a match, an unmatched caller gets no rows unless they qualify for the coverage exemption described above.

More detail is available in [Known limitations: Row security](../concepts/known-limitations.md#row-security).

---

## Administrators and simulation

Simulate and query execution report a compilation error when a rule cannot be compiled.

The verified grant of a tenant administrator exempts their JDBC and Excel sign-in from the coverage check, so they see every region when no rule matches, including ones a France manager must not see. Use Simulate with the manager's role, for example `region_manager_emea`, and a probe query to inspect restricted rows.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| An administrator's report shows more rows than a regional manager's | No named rule matched the administrator, whose verified grant exempts them from the coverage check | Check the compiled policy for the manager's subject and the administrator's signed-in session |
| A user reports an empty report, or a total showing 0, with no error | Their compiled filter matches no rows. This is a valid empty result, not a failure, so no client sees an error | Work through the checks in "An empty result is a valid answer, not an error": compiled string, role spelling, mapping row, rule combination, then the data itself |
| Query refused with "Your row security could not be applied to this statement" | A subquery or CTE in the statement does not return the field your row security filters on, or returns it from two tables | Return that field from the subquery (once), or query the model directly. The query is blocked rather than returning unfiltered rows |
| Query rejected with `row_security_unsupported_shape` | The query shape cannot be safely constrained by the active rules | Rewrite it as a plain SELECT, or a UNION of plain SELECTs, over the model |
| Simulate compiled string is deny-all (`0 = 1`) for the target user | No named rule matches the values entered for its attribute source | Verify the actual subject and correct the grant, subject or rule as appropriate |
| Two users in the same role see different rows | The rule is `user_mapping`, not `role_predicate` — and the mapping table's allowed values differ per user | Expected. Use `role_predicate` if per-role scope is needed |
| User mapping rule returns zero rows for a valid user | Mapping table has no row for that user | Add a row, or fall back to a role-predicate rule for users without mapping rows |
| Creating or editing a rule through the API returns HTTP 422 with a list of errors | The rule, with your change applied, lacks a field its rule type requires (for example `attribute_claim_name` for a `saml_claim` source). Create and edit apply the same check, and the stored rule is left unchanged | Read each entry's `loc` (the field) and `msg` (the reason) in the `detail` list, supply the missing field, and send the request again |

---

## Related

- [Define dimensions](define-dimensions.md)
- [Configure aggregates](configure-aggregates.md)
- [Configure pocket tables](configure-pocket-tables.md)
- [View diagnostics](view-diagnostics.md)

---

← [Usage Analytics](usage-analytics.md) | [Home](../index.md) | [Data Tags →](data-tags.md)
