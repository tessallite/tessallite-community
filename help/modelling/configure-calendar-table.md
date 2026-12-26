---
title: "Configure Calendar Table"
audience: modeller
area: modelling
updated: 2026-12-11
---

## What this covers

A calendar table holds one row per date with pre-computed period columns — year, quarter, month, week, day. A time hierarchy can take its levels from these columns. Period-aware time variants (`_ytd`, `_prior_year`, `_yoy_growth`, ...) then read their periods from the levels of that hierarchy.

A calendar table is **not required** for most time variants. For standard, fiscal, ISO Week, and Thai Buddhist calendars, Tessallite can generate the time hierarchy's levels from the date column itself. Either way, a time variant reads its periods from the hierarchy's levels and uses the published calendar for rolling window spacing. Physical calendar tables are required only for table-bound calendars and explicit physical-table workflows:

- **Retail calendars** - the 4-week/5-week period pattern cannot be expressed as simple date arithmetic and requires a physical lookup table.
- **Hijri calendars** - month and year boundaries depend on the calendar authority used, so Tessallite must read the mapping from a bound table.
- **Dense date enumeration** - when a query needs every date in a range (including dates with no fact rows), a calendar table provides the dense spine.
- **Custom period definitions** - non-standard period boundaries (e.g. company-specific fiscal periods, 13-period years) that do not follow a formulaic pattern.

Tessallite supports six calendar types: Standard (Gregorian), Fiscal, ISO Week, Retail, Hijri (Islamic), and Thai Buddhist. A single model can use multiple calendar types, for example fiscal for finance and 4-5-4 for retail reporting. A physical table is only needed when the calendar type or modelling workflow requires one. See [Calendar Types](../concepts/calendar-types.md) for when to use each type.

This article explains how to create, bind, and manage calendar tables.

## Calendar table requirement rule

Use a physical calendar table only when the calendar or workflow needs one. For standard, fiscal, ISO Week, and Thai Buddhist calendars, the time hierarchy can be generated from the date column, so time variants need no bound table. Retail and Hijri time variants need a bound physical calendar table. Dense date enumeration, custom business period columns, coverage checks, and calendar dimension aliases also need a bound table because those workflows join to or inspect real calendar rows.

When you bind an existing table, map the real source columns. Do not keep default names such as `date_key` or `year_no` unless those columns actually exist in the source.

---

## Before you start

- The data source must be added to the project. See [Add a data source](add-a-data-source.md).
- You need either: (a) write access on the source — enable "Allow Tessallite to run DDL on this source" on the connection, see [Auto-create requires write_access](#auto-create-requires-write_access) below — in which case Tessallite can run the DDL and auto-create the calendar; or (b) an existing calendar table on the source that follows the standard column shape below.
- Auto-create is supported for all three source types: **PostgreSQL**, **BigQuery**, and **Spark/Hive**.

---

## Standard column shape

| Period | Column name |
|---|---|
| Date | `date_key` |
| Year | `year_no` |
| Year caption | `year_label` (generated calendar tables; caption-only) |
| Half | `half_no` |
| Quarter | `quarter_no` |
| Month | `month_no` |
| Week | `week_no` |
| Day of month | `day_no` |

`date_key` is the only required column. Period columns are optional but a variant that needs a missing period column will be silently dropped from the catalog.

Standard generated calendars also include `year_label`, with the same plain
integer value as `year_no`; the tenant format only changes captions for fiscal
and NRF retail years that span two calendar years.

## Fiscal and retail year captions

Fiscal and NRF retail calendars emit a caption-only `year_label` beside the
numeric `year_no`/`retail_year` key. Choose the tenant-wide convention with
`calendar.fiscal_year_label_format` through
`GET`/`PUT /api/v1/tenants/{tenant_id}/calendar-settings`:

| Token | Example for a year starting in February |
|---|---|
| `start_year` (default) | `2025` |
| `span_short` | `2025-26` |
| `span_long` | `2025-2026` |
| `span_fy` | `FY25-26` |
| `end_year` | `FY2026` |

The numeric year remains the key, sort, and join field. January-start fiscal
calendars and ISO week calendars always use the plain integer. Existing source
tables need a normal calendar rebuild before `year_label` is available; until
then Excel, Power BI, and XMLA metadata deliberately fall back to the numeric
key. Unknown tokens are rejected with HTTP 422.

---

## Choosing the right calendar type

| Type | Use when | Fiscal start month |
|---|---|---|
| Standard | Reporting follows the common Gregorian calendar | n/a |
| Fiscal | Financial year starts on a month other than January | Required |
| ISO Week | You need ISO 8601 week numbering (logistics, EU reporting) | n/a |
| Retail | Retail or CPG like-for-like weekly comparisons | n/a |
| Hijri | Islamic finance or Middle Eastern government reporting | n/a |
| Thai Buddhist | Thai government or financial institutions | n/a |

Select the type in the **Calendar type** dropdown when creating or binding a calendar. The type determines which period columns the DDL generates. Time variants then read their periods from the hierarchy levels built on those columns.

In **Bind existing**, map at least two period columns to generate a hierarchy from a fiscal, Retail, or Hijri calendar table. For fiscal tables, map year, half-year, quarter and period columns whose values follow the fiscal start month. Use **Fiscal period column** for the column where 1 is the first month of the fiscal year. A mapped **Day** column must hold the day of the month (1–31) or a date or timestamp on the same calendar day as the **Date** column. The generated fiscal hierarchy groups Day by the day of the month in either case and keeps the full date for calendar joins and time calculations. Date intelligence checks the mapped fiscal keys before saving the hierarchy. Editing or rebinding these mappings for an existing generated fiscal hierarchy runs the same check. If a mapping is refused, choose a column with the correct values or regenerate the calendar.

---

Select **Weeks per retail quarter** when using a Retail calendar. The choices are 4-5-4 (default), 4-4-5, and 5-4-4. For a table you generate yourself, declare the pattern in **Bind existing**. If you leave the choice blank, rebind keeps the saved pattern and calendars without a saved pattern use 4-5-4. Use **Generate new** to change the pattern of a calendar Tessallite generated. ISO weeks use the separate `iso_year` key.

## Steps — generate a new table

1. Open the **Sources** panel in Model Builder.
2. On the data source row, click the **calendar icon**. The icon shows blue once a calendar is bound.
3. Switch to **Generate new**. Choose **Bind existing** instead if the dates already live in a source table.
4. Select the **Calendar type** from the dropdown.
5. If Fiscal is selected, set the **Fiscal year start month** (e.g. April).
6. Set **Physical table name** (e.g. `calendar_fiscal`). Enter the table name only — Tessallite qualifies it automatically using the source's schema or dataset configuration:
   - **PostgreSQL:** prefixed with the connection's schema setting (e.g. `sales_data.calendar_fiscal`).
   - **BigQuery:** fully qualified as `project_id.dataset.table_name` (e.g. `my-project.analytics.calendar_fiscal`). The project ID comes from the connection credentials; the dataset comes from the source configuration. Identifiers containing hyphens (common in GCP project IDs) are automatically backtick-quoted in the generated DDL.
   - **Spark/Hive:** prefixed with the database setting if configured.
7. Enter a **Calendar name in this model**, such as `finance_dates`. This name is separate from the source table name. You may also enter a friendlier **Display name**.
8. Choose a **start date** and **end date** that cover the dates you need.
9. Click **Generate**. Tessallite creates the source table and registers your named calendar. It does not assign it to date columns or add joins or hierarchies. Choose where to use it in the next step below.

### How Generate builds the table

Generate works in three steps, so building a large calendar never blocks other work on the model:

1. **Check.** Tessallite checks the request against the model: the table name, the calendar type, write access, and whether published reports use the table.
2. **Build.** Tessallite builds the table on the source in two statements. The first creates the empty table. The second fills one row for every day in your range, keyed on `date_key`. Other edits to the model are not blocked while this runs.
3. **Attach.** Tessallite registers the calendar in the model.

The fill can be run again safely. Running it twice, or after an interruption, leaves exactly one row per day. Where the source supports it, the fill is one `MERGE` (BigQuery, Snowflake, SQL Server, Databricks) or an upsert (PostgreSQL). On Redshift it deletes the rows and inserts them again. On Spark parquet tables it overwrites the table.

If a deployed version uses the table, Generate refuses to rebuild it. Generate under a new physical table name, then deploy the new calendar binding before retiring the old table.

For other existing tables:

- **Same calendar type, new date range.** Generate updates the rows in place and removes days outside the new range.
- **Different calendar type, or a table you supplied.** Generate asks for confirmation before dropping and rebuilding the table.
- **The source account cannot drop the table.** Generate asks for a new table name and suggests one, for example `calendar_3f9a`. Accept it or type your own; Generate then builds the calendar under that name and leaves the old table unchanged.

If the build fails, Tessallite removes the partial table and leaves the model unchanged, so you can run Generate again. The model is not locked while the table is built, so you and others can keep editing the model. Avoid changing the same calendar's fiscal settings or date range from two places at once: the change that finishes last wins, and the table may then not match it. Run Generate again to bring them back in line.

### Auto-create requires write access

The Generate button only runs DDL when the project connection has "Allow Tessallite to run DDL on this source" enabled. This is a deliberate opt-in so Tessallite can never write to a source the operator hasn't explicitly approved. If the flag is off, Generate returns the DDL in the error payload and asks you to use the script + bind path.

To enable the flag: open **Connections**, edit the connection, and check the "Allow Tessallite to run DDL on this source" checkbox under the connection settings. For BigQuery, the service account also needs the BigQuery Data Editor role (or higher) on the target dataset.

For PostgreSQL calendar storage checks, the source login needs `EXECUTE` access to `pg_catalog.pg_control_system()` in the source database. Tessallite uses the cluster and database identity to recognize the same calendar across different network addresses. If Tessallite cannot verify the source location, ask your source administrator to check this permission.

---

## Steps — bind an existing table

1. Open **Sources → Calendar** as above.
2. Click **Bind existing**.
3. Enter the **Physical table name** (schema-qualified if required by your source).
4. Enter a **Calendar name in this model** and an optional **Display name**. This does not rename the existing source table.
5. Map the actual date and period columns. For a fiscal or retail calendar, choose a separate year caption column if you want one; that choice is saved for later hierarchy setup.
6. Click **Bind**. Your named calendar appears in the model. Choose its date associations next; binding alone adds no joins or hierarchies.

---

## Changing a registered calendar

Binding a registered table again, or pressing **Generate** on it, keeps the model in step with the new column mapping:

- Hierarchies set up from the calendar move to the newly mapped period columns and take the new fiscal start month. Hierarchies you built by hand are not changed.
- Aggregates grouped by fields that depend on this calendar stop being used until they are refreshed, including calculated fields and fields without the time flag. Reports read the source in the meantime; aggregates of other calendars are unaffected. A refresh that was already running when the calendar changed is discarded, and the aggregate is rebuilt against the new calendar.

An automatic rebuild builds the table first, with no lock on the model, and then
applies the metadata edit under the model lock. Another edit of the same calendar
made while the table is being built is refused; try it again when the rebuild
finishes.

A period mapping cannot be cleared while a generated hierarchy level still uses it. Remap or remove that level first; a refused edit keeps the calendar and its reports unchanged.

An older fiscal or retail hierarchy that reads its periods from the fact table's date moves to the calendar only when every one of its levels can use a calendar column. A fiscal level never takes the calendar's week column, which numbers ISO weeks, so a fiscal Week level is always one that cannot, even when an earlier release already keyed it on the calendar; remove it from the hierarchy. A level you keyed yourself in the hierarchy editor is never changed automatically. In a fiscal hierarchy it is named as well when it stays off the calendar beside calendar levels, including a Week level you keyed on the calendar's week column; in a retail hierarchy it is named only when other levels would move to the calendar beside it. If a calendar edit or **Generate** names levels that cannot, map a calendar column for each of them, remove them from the hierarchy, or delete the hierarchy and recreate it through **Hierarchies > New > Date intelligence**, then try again; the refused edit keeps the calendar, the hierarchy and its reports unchanged. A hierarchy an earlier release moved only partly, with some levels on the calendar and others still on the fact date, is treated the same way: the next calendar edit, **Bind** or **Generate** moves its remaining levels, or is refused and names them. This holds also when the Year level was removed from the hierarchy. A flat time dimension that Tessallite generated with the hierarchy follows its level onto the calendar, also when an earlier release left it on the fact date. When the calendar history cannot show that such a dimension was left behind rather than re-keyed by you, the edit is refused and names it: key it on its level's calendar column in Dimensions, or delete it, then try again. A time dimension you created yourself is never changed.
When a hierarchy level moves to another column, its previous key format is
cleared; declare a new format if the replacement needs one. History restores
the previous key and its recorded format together. Undo and Redo accept
equivalent short and fully qualified names for the same source table.

You can give a registered calendar a new **Fiscal year start month** or a new **Calendar type** (for example Standard to Fiscal), also while its period columns are mapped and hierarchies are built on it:

- **Generate** runs again for the new type and month over the same dates. For an existing source table, including one with no calendar registration, you must explicitly confirm before Generate drops and rebuilds that table in place. The confirmation names the physical table and warns that extra columns, rows, constraints and indexes will be lost. Cancel leaves the model and table unchanged. No separate table is created.
- A warning tells you that data mapped to the calendar does not match the change until you redo the mapping. Check the hierarchies, dimensions and attributes built on the calendar. Generate refuses to replace a physical table used by published reports. Generate under a new physical table name, bind it in the draft and deploy its binding before retiring the old table. This warning appears once, only when the type or fiscal start changes.
- If Generate cannot run, the edit and its metadata changes are rolled back. A table that Generate built is reused when you run it again.
- After a type change, a warning names the hierarchies still built for the old type. They are not converted. **Hierarchy Health** reports each one as a calendar type mismatch until you create it again for the new type.
- Generate removes generated hierarchy levels that the new type cannot supply and names the removed levels in its warning. For example, changing to Retail removes a generated Day level. Levels you add to a generated hierarchy are kept when their keys survive. A hierarchy or level you built by hand keeps its delete guard and is named if it uses a column the rebuilt table would remove. Levels whose generated ownership is unknown keep that guard too. Pruning also refuses when a level still has display, filter or comparison attributes; move or explicitly remove those attributes first. Generated companion dimensions with fact-group bindings are also protected; move or explicitly remove the bindings before changing the calendar type.
- Only companion dimensions recorded as generated are removed with those levels. A time dimension you built by hand keeps its delete guard even when it uses the same column as a generated level.
- After a successful rebuild, every calendar alias lists only columns that the new type generates. ISO Week, Hijri and Thai Buddhist calendars do not have `year_label`; a field still using that caption must be changed before Generate can run.
- History **Undo** restores the previous generated year captions when history recorded them. It is refused when Generate removed levels, companion fields, columns or captions that history cannot restore. It also refuses if calendar mappings, the model alias or display name changed after Generate, including for a newly generated calendar. Older history without enough metadata to check those edits refuses too. Undo also preserves later visibility, type, display-name and other metadata edits on columns it created. Redo requires the complete recorded calendar definition and refuses after an intervening calendar edit or Generate. The current calendar and later edits stay intact. To return to the previous calendar type, generate that type explicitly and recreate its missing levels and fields.

Some changes are refused, with a message that names what to change first:

- **Generate** over a table when a field, hierarchy or either side of a join you built by hand uses a column the rebuilt table will not have. The refusal identifies what to change first. Generate replaces the table's columns with its own.
- A new year caption column that the year level already uses in another role. Remove that role from the level, or choose another column.

When you publish an older saved model, Tessallite assumes its calendar tables and mapped period values are unchanged. Publishing checks that each qualifying calendar join has unique keys on the calendar side. If the source does not answer, the model is still published. You can publish a model first and connect it to its source later.

When you change where a connection points, Tessallite checks that the destination preserves the deployed date keys (including timestamp times) and mapped period keys for every deployed calendar, including year-only calendar bindings. Generated calendars and calendars bound as fiscal with a date mapping must also match their declared period boundaries, while manually bound calendars preserve their deployed mapped period values regardless of whether the destination was generated. If verification fails, reports keep using the existing connection. Keep the current source accessible during the edit so Tessallite can compare its keys. If the current source cannot be read, for example because an imported connection has no password yet, there is nothing to compare: the new settings are saved, and the model is linked to the new source.

---

Undo applies only to the latest active Generate token. After a later Generate, an older active token returns a conflict and leaves the current calendar intact. Undo also refuses to restore an existing calendar after a later Update or Bind changes its definition, or when older history lacks the complete definition needed to check it. Generate the intended definition explicitly instead.

If Generate names an older fiscal or retail hierarchy with missing generation provenance, review its authored levels and dependencies first. Remove that hierarchy and any retained calendar-association join for its source date, then recreate it through **Hierarchies > New > Date intelligence**, choosing the same source date and calendar, then retry Generate. Restoring an older model snapshot preserves that hierarchy and can require the same repair.

## Extend a generated calendar

From **Sources → Calendar → Current**, select **Extend dates** next to the generated calendar. Enter the first and last dates to add and select **Extend dates**. Tessallite adds missing dates using the existing calendar rules and preserves all stored dates and periods. Published reports keep the same binding. Reports that use stored results refresh after the source changes. If you added custom source columns to the generated table, add the dates on the source and supply values for those columns.

## Unregister an unused calendar

In **Calendar tables**, open **Current**, choose **Unregister** and confirm. Remove dependent aliases, joins, measures and hierarchies first, including date hierarchies generated from expressions. Unregistering keeps the physical source table. The existing model table becomes an ordinary dimension table and keeps its alias and columns. **Undo** restores the registration with its original fiscal start month.

---

## Script-only mode

If your security policy disallows write access from Tessallite, switch to the **Get script** tab, click **Show DDL**, copy the output, and run it on your source. Then come back, switch to **Bind existing**, and bind the table. Same outcome as auto-create, with you in control of the write.

---

## Using the calendar in the model

Choose how to use your calendar after registering it:

1. When adding or editing a date dimension, choose its calendar in the association controls.
2. To set up several date columns, open **Hierarchies → New → Date intelligence**, choose a **Calendar table**, select the date columns and click **Set Up Selected**. The calendar starts unselected.
3. For separate uses such as order and delivery dates, use **Create alias** on the calendar row in **Sources**, name each alias, and add the appropriate joins. Both generated calendars and existing-table calendars support this action. See [Dimension Aliases](dimension-aliases.md).

Ordinary date hierarchies can still be generated from a date column without a physical calendar. Time variants follow the hierarchy built on the base measure's Default date dimension. See [Configure Time Variants](configure-time-variants.md).

A calendar table adds value in these scenarios:

1. **Retail periods** — the irregular 4-week/5-week pattern cannot be expressed as date arithmetic. Generate a table with the selected pattern or bind an existing table and map its period columns. Time variants follow the resulting hierarchy.
2. **Dense date spine** — queries that need every date in a range (including dates with no fact rows) use the calendar table as a dense join source.
3. **Custom period columns** — if your organisation uses non-standard period definitions (e.g. 13-period years, company-specific fiscal quarters), store them as columns in a calendar table.

---

## Check calendar coverage

Use **Check calendar coverage** to confirm the calendar actually spans your fact data *before* you rely on period rollups. The check compares the date ranges and checks for missing calendar days inside the overlap. For an integer `YYYYMMDD` fact column, it also checks that each non-null key matches a calendar date. If a probe fails, **Could not check calendar coverage** shows the reason.

This matters because of a quiet failure mode: if some fact dates fall **outside** the calendar — for example the fact table has 2026 rows but the calendar only goes to 2025 — those rows get NULL period values and **drop silently out of period rollups**. Your year-to-date and monthly totals would simply under-count, with no error to warn you. The coverage check turns that silent gap into a clear message: it reports the exact fact range and calendar range so you can see the shortfall and extend the calendar to cover it. A green result means every fact date is covered.

If the check reports unmatched integer keys, check that the keys encode valid dates and that those dates are in the calendar. Run the coverage check whenever you load new fact data, change the calendar's range, or notice a period total looking lower than you expected.

The coverage check is a modelling action, not a reporting one. It reads the physical calendar and fact tables directly, without the persona filtering that applies to normal queries, so it is offered to modellers and administrators only, and it can be pointed only at a table and date column the model already contains. Viewers do not see the button; a request for a table outside the model is refused.

---

## Troubleshooting

- **"The connection does not have 'Allow Tessallite to run DDL on this source' enabled"** — the write access checkbox is not checked on the connection. Edit the connection and enable it, or use the Get script + Bind existing path instead.
- **DDL syntax error with hyphens** — if you see an error mentioning `Expected end of input but got "-"`, the table name contains an unquoted identifier with hyphens. This is fixed in current builds; Tessallite automatically backtick-quotes BigQuery identifiers. If you still see it, check that the table name field contains only the bare table name (e.g. `calendar`), not the full path.
- **Building calendar table failed** — the source rejected the create or the fill. Common causes: insufficient permissions, schema or dataset doesn't exist, table name collision. The message describes the source outcome and whether the table needs checking before retrying.
- **Generate under a new table name?** — the source account may create tables but not drop this one. Accept the suggested name (your name plus four characters, for example `calendar_3f9a`) or type another. The old table stays as it was; unbind it later if you no longer need it.
- **The calendar changed while it was being built** — the calendar's definition no longer matched the table that was built, so the table was not attached. Run Generate again; it reuses the table.
- **Generate succeeded but a time variant still doesn't show** — check the variant uses a period column you actually have. `_yoy_growth` needs `year_no`; `_qtd` needs `quarter_no`; missing optional columns silently drop the variant from the catalog.
- **Calendar already exists with a different shape** — bind the existing table instead, then edit the column mapping inline (see Bind existing).

---

## Best practices

- **Naming convention:** Use `calendar_<type>` naming — `calendar_standard`, `calendar_fiscal`, `calendar_445`. Consistent names make it obvious which table serves which purpose.
- **Date range:** Cover at least 5 years past and 3 years future. If your fact data extends beyond the calendar range, queries for those dates return NULL period values.
- **One calendar per type per source:** Don't create two standard calendars on the same source. If you need the same calendar type for two different date columns, use dimension aliases instead (see [Associate Calendar with Dimensions](associate-calendar-with-dimensions.md)).
- **Don't over-provision:** Only create calendar types you actually use. Each adds a physical table and increases aggregate combinatorics.

---

## Pitfalls

- **Calendar doesn't cover the fact data range.** If your sales data goes back to 2018 but the calendar starts at 2021, any time variant for 2018-2020 returns NULLs. Check the date range before creating.
- **Duplicate calendar tables.** Creating two standard calendars on the same source causes ambiguity when associating dimensions. Delete or unbind the duplicate.
- **Forgetting to register after manual DDL.** If you used Get script + ran the DDL yourself, you still need to bind the table in Tessallite. The physical table exists on the source but Tessallite doesn't know about it until you bind.

---

## Related

- [Calendar Types](../concepts/calendar-types.md)
- [Associate Calendar with Dimensions](associate-calendar-with-dimensions.md)
- [Multi-Calendar Best Practices](multi-calendar-best-practices.md)
- [Configure Time Variants](configure-time-variants.md)
- [Add a data source](add-a-data-source.md)

---

← [Understanding Window Functions](window-functions.md) | [Home](../index.md) | [Associate Calendar with Dimensions →](associate-calendar-with-dimensions.md)
