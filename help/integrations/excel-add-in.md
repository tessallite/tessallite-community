---
title: "Tessallite Excel Add-in"
audience: analyst
area: Integrations
updated: 2026-10-09
---

## What This Covers

### Result status and formula recovery

Agent answers distinguish Complete, Preview, Partial and Unknown. Preview is a
complete answer with fewer displayed rows; Partial means a system cap excluded
rows; Unknown means a historical answer has no completeness evidence. An
explicit top-N is complete for that bounded question. Status survives reload.

Insert Table can request a larger governed extraction for a supported query,
preserving model, persona, filters and requested limits. If extraction is capped,
the table has a visible status outside its business rows and result identity in
workbook metadata. Unsupported scope/replay is blocked. Charts and local
PivotTables require verified complete data.

Login alone does not trigger a formula-binding warning. A bounded check follows
a TESSALLITE formula write; native CUBE formulas do not start it. Concurrent
formulas share one context read. A stalled read reports a specific error after
25 seconds; network requests have separate timeouts. Run TESSALLITE.DIAG for
context details. If functions remain unbound, reinsert the add-in from Insert >
My Add-ins > Shared Folder. Warnings occupy one bounded region above controls;
an outage uses the retry banner.

The Tessallite Excel add-in brings the semantic layer directly into Excel as a task pane. You build reports by dragging governed measures and dimensions, ask the conversational agent questions, insert values, charts, and PivotTables, drill through to detail rows, and switch personas without leaving the workbook. Every number comes from the same deployed model that powers the web app, so the figures match exactly.

---

## When To Use The Add-in

Excel can also connect to Tessallite as a native PivotTable over XMLA (see [Excel PivotTable Features](excel-pivottable-features.md)). Use whichever fits the task:

- **Add-in** - guided report building, the conversational agent inside Excel, persona switching, connectionless value functions, local PivotTables, and one-click insert of answers, tables, and charts. Best for analysts who want help assembling a report without creating a workbook data connection.
- **Native XMLA PivotTable** - the familiar PivotTable field list with slicers, Show Values As, and timelines. Best when you already think in PivotTables.

Both read the same governed models and honour the same row security and persona rules.

---

## Install The Add-in

The add-in is an Office.js task pane served over HTTPS. Office refuses to load task panes over plain HTTP, so the add-in must be reached over `https://` with a certificate Excel trusts.

1. Obtain the add-in manifest (`manifest.xml`) from your administrator. It points at your Tessallite deployment's add-in host (port `3443` in local installs).
2. In Excel, go to **Insert > Get Add-ins > My Add-ins > Upload My Add-in**, and select the `manifest.xml` file. On Excel for the web, use **Insert > Office Add-ins > Upload My Add-in**.
3. Open the add-in from the **Home** tab. The Tessallite task pane appears on the right.
4. Sign in with your tenant slug, email, and password. If you use single sign-on, enter a personal access token from the web app in the password field. Remember this profile saves the server, tenant and email for your next sign-in. Check the server address before switching or removing a profile. If sign-out is incomplete, select Retry and wait for the workbook to refresh before using its results. With the pane open, activity in the pane or a worksheet selection change in the last 15 minutes allows automatic renewal for up to eight hours.

Administrators download the manifest from **Settings > Endpoints** in the web app, where there are two buttons:

- **Download Deployed Manifest** - the server-generated manifest, already pointed at the live deployment. This is the one to hand out because it is always current.
- **Download Custom Manifest** - generates a manifest for a different server URL, for example a local-dev host or a custom domain. Use this only when the add-in must point somewhere other than the deployment you are signed in to.

Prefer the deployed manifest unless you have a specific reason to retarget it.

**For the administrator who installs the server.** The deployed manifest carries the address Excel loads the add-in from, and that address is fixed when the server is built. It comes from the setting `PLUGIN_PUBLIC_URL` in the server's `.env` file. If the setting is absent, the manifest names `https://localhost:3443`, which works only for Excel on the server machine itself. For a server that other computers reach by name, set it to that name before building, for example `PLUGIN_PUBLIC_URL=https://reports-server:3443`, and rebuild the server. Use the machine name the server's certificate covers, not an IP address. The check that runs at the end of a deployment prints a warning while the published manifest still names `localhost` on a server that is reached by a machine name.

**For the administrator of a Community installation.** The installer provisions HTTPS and the prebuilt frontend publishes a manifest for the configured machine name and add-in port. Each Windows client must trust the installer-generated CA in the Local Computer Root store and install the revocation list in the Local Computer CA store. Follow the bundle README's HTTPS / TLS procedure, then hand out the file from **Download Deployed Manifest**.

### Install From A Trusted Shared-folder Catalogue

For local development or an internal pilot, your administrator may give you a shared-folder catalogue URL instead of asking you to upload a manifest file manually. The catalogue folder contains the add-in manifest. Excel must trust that folder before it can show the add-in.

The add-in works with Excel for Windows from Microsoft 365, with a one-time purchase of Excel 2019 (such as Home and Student) or 2021, version 2002 or later, and with volume-licensed Excel 2021 or later. A volume-licensed Excel 2019 and Excel on iPad cannot load it.

Use this flow on Excel for Windows:

1. Copy the shared-folder URL from your administrator. It should look like a Windows shared folder path, for example `\\SERVER\Share\TessalliteExcelAddin`.
2. In Excel, open **File > Options > Trust Center**.
3. Click **Trust Center Settings**.
4. Open **Trusted Add-in Catalogs**.
5. Paste the shared-folder URL into **Catalog URL**.
6. Click **Add catalog**.
7. In the list of trusted catalogues, tick **Show in Menu** for the catalogue you just added. Only one shared folder can have this tick; if another one has it, see [Troubleshooting](#troubleshooting).
8. Click **OK**, then close and restart Excel.
9. In Excel, open the blue **Add-ins** button on the ribbon. In many Excel builds the tooltip says **Insert Add-ins**.
10. Open the **Shared Folder** tab.
11. Click **Refresh** in the top-right corner of the add-ins window.
12. Select the Tessallite add-in tile, then click **Add** or **Close** when Excel confirms it.
13. Look for the Tessallite ribbon button. It is usually on **Home**, **Insert**, or **Developer**, depending on the Excel build and ribbon layout.
14. Click the Tessallite ribbon button. The Tessallite task pane opens on the right side of the workbook.

If the Shared Folder tab says there are no add-ins available, verify that the catalogue folder contains a valid `manifest.xml` file and that Excel was restarted after the catalogue was added. If the task pane opens but shows the wrong server URL, the catalogue is pointing at the wrong manifest.

---

## Persona and fact group in the workbook

Click the project/model title in the header to choose Persona and, for a model with several declared groups, Fact group. No-group and single-group models keep a compact selector. Automatic preserves existing access and automatic model selection; missing saved IDs or failed group metadata block actions instead of selecting a broader context.

The pane confirms the current model, persona, group and deployed-version context in workbook storage before invalidating caches and requesting recalculation. Report Builder, TESSALLITE functions, KPI/member requests, drill and Agent sends use that context. A delayed old-context result cannot populate the current pane, cache or later insertion. An already inserted table is historical workbook data until its supported governed refresh completes.

Native **CUBE** formulas and XMLA PivotTables use one workbook connection named `Tessallite`, whatever the model, persona and group. The connection serves the model, persona and group of the server URL it was created with. The add-in cannot read Excel's native connections, so the Live Connection Wizard shows the full server URL and catalog for the current model/persona/group, and you confirm in the wizard once you have set the connection up; the workbook records what you confirmed. With no persona or group selected, the server URL is the plain gateway address ending in `/api/v1/xmla/` and the catalog is the model's qualified catalog: this is also the connection the model's Office Data Connection (.odc) file creates, so you confirm such a connection in the wizard as it is. When you continue from the wizard's first page to the setup steps, the workbook's earlier confirmation is withdrawn and the withdrawal saved, because those steps change the connection; if you close the wizard before confirming again, nothing is confirmed, also after the workbook is reopened. If the workbook cannot save the withdrawal, the wizard says so and does not show the setup steps. On the last page, check the connection's name, server URL and catalog, then confirm: this saves your setup but does not prove the connection works. If the workbook cannot save your confirmation, the wizard says so and nothing is confirmed; confirm again. Once it is saved, close the wizard and insert a CUBEVALUE for a measure whose total you know, check the number, then use Data > Refresh All and check it again. The add-in inserts CUBE formulas, and drills through a `CUBEVALUE` cell, only while the pane's current selection is the one the workbook records; otherwise it refuses and says why, so a formula never shows another selection's numbers as the current one's. Pane storage or recalculation does **not** rewrite an existing native connection. Every CUBE formula in a workbook uses the same connection, so changing its server URL changes what the formulas already in the workbook return: for a second model, persona or group, use a separate workbook or the connectionless TESSALLITE functions. Verify the connection in Windows Excel before relying on its refreshed values.

A working per-model choice cannot rewrite a published composite operand group. Unsupported historical extraction or conflicting group replay is refused; it never inserts an unscoped result as current. See [Model Personas in Agent Chat](../agent/project-personas.md) for current-turn context.

---

## Report Builder

Open **Analyse**. Click the project/model title in the header to choose the project, model, persona and fact group. The gear menu holds saved profiles, Diagnostics and sign-out; the footer shows connection status and persona. Click the brand mark for plugin information.

The brand information and **Diagnostics** show the same version. Give support
the full version shown there. Excel's add-in details use the three version
numbers followed by `.N` for a release candidate `-rc.N`, `.9999` for a stable
release, or `.0` for an internal build.

The four compact field zones sit above an icon toolbar. Hover or focus an icon for its action label. Search, Certified and sort controls sit above the collapsible field sections.

Report Builder assembles a query from governed objects and writes the result to the sheet:

1. Pick a model. The measure, dimension, and hierarchy libraries populate with the objects you are allowed to see.
2. Use the field-row action icons to add objects to **Rows**, **Columns**, **Values**, and **Filters**, or start from a layout in the template picker.
3. Click the **Table** toolbar icon. The result range is written to the active sheet with friendly display names as headers.

Because the add-in queries the deployed model, aggregate routing, calculated measures, and time variants all apply automatically. Member-list requests use that same deployed definition and never fall back to draft metadata. If discovery fails because the deployed definition is unavailable, the failure is retained in query history as `snapshot_unavailable` so an operator can distinguish deployment repair from an invalid dimension request.

### Connectionless Values And Local PivotTables

The normal add-in insert path does not require a workbook-level OLAP connection named `Tessallite`.

- Clicking the measure value insert action writes a `TESSALLITE.VALUE` custom function, for example `=TESSALLITE.VALUE("inventory","shipping_cost")`. The function uses the same sign-in session and selected model as the task pane.
- Single-cell KPI value, status and trend inserts write `TESSALLITE.KPI`, for example `=TESSALLITE.KPI("inventory","shipping_cost","status")`.
- Local PivotTable inserts run the Report Builder query through Tessallite, write a flat grouped result into a hidden backing sheet, create a namespaced `_tsl_data_*` Excel Table, and build a native Excel PivotTable over that table using the Rows, Columns, Filters, and Values zones.
- Inserted and refreshed data use native Excel values for declared dates and timestamps within Excel's date range. Timestamps with a time zone display in UTC. Timestamps with sub-millisecond precision stay as text to preserve their exact values, and date-shaped codes stay as text.
- Declared numeric dimensions use native numbers when the values fit Excel's 15-significant-digit precision and numeric range. More precise or out-of-range values and text identifiers stay as text. Whole-number dimension values with an absolute value of 9,007,199,254,740,992 or greater also stay as text to preserve every digit.
- If a refresh or a confirmed overwrite replaces a cell formatted as text, a date, or a time with a numeric quantity, the cell uses its declared measure format or Excel's General format.
- Local PivotTable inserts only accept additive standard measures. Use **Insert Table** or the advanced CUBE formula path for calculated, variant, semi-additive, or non-additive measures so Excel does not re-aggregate a value that must stay at its governed grain.
- A measure in the **Filters** zone (for example `Total Fees > 10000`) is applied by the query and is not added to the PivotTable as a field. A local PivotTable that combines a measure filter with a dimension filter that is not already on Rows or Columns is refused, because the extra dimension would change the groups the measure filter is tested on. Insert the report as a table, or move the dimension to Rows or Columns.

**Complete and partial results.** Without a Top N limit, Report Builder asks for every row up to the Excel extraction limit and Tessallite reports whether the result is complete. An inserted table carries a status line under it: complete, or partial with the number of rows shown and the minimum number that exist. Charts require all requested rows, and local PivotTables require the full matching population. The Top N template shows a removable row limit below the report layout. Removing either template field or changing the descending sort on the ranking measure clears the limit. When the full requested ranking is returned and the result identifies categories and measures, the chart title shows the Top N limit. The chart’s backing table and the standalone table both show the ranking limit and mark the population partial when additional rows match. Report Builder charts and their backing tables reserve the missing and empty labels for those members. Literal lookalikes gain a leading backslash, and other caption collisions receive a suffix. A chart keeps each member's own spelling, including spaces and date-like text; a result with two rows for the same chart point is refused rather than drawn with one value. On Excel versions older than Excel API 1.13 (for example volume-licensed Office 2019) the status line is still written, but Excel may extend the table to include it.

**Cross-tabs.** When dimensions are on **Columns**, an empty value and a missing (null) value stay separate members; their row labels and column headers show `(empty)` and `(null)`. A column header whose text spells `(null)` or `(empty)` gets a leading backslash, and column headers that would otherwise read the same, ignoring letter case, get a suffix such as `(2)`. A local PivotTable labels its members the same way, and members that differ only in letter case get a suffix, because Excel would otherwise group them as one item. A chart of a cross-tab puts the **Rows** members on the category axis and draws one series for each **Columns** member, or for each member and measure when there are several measures, with the values the query returned; in a table, each member column takes its measure's number format. Report Builder uses a line chart when the axis contains only time fields. It uses columns or bars when the axis includes other categories. These charts show positive and negative values on a numerical axis. A cross-tab spreads every column member across the sheet, so it can be far wider and larger than the query result. Before building one, Report Builder checks its size. A cross-tab wider than Excel's 16,384 columns, or larger than 1,000,000 cells, is refused with a message giving its size; nothing is inserted and no members are dropped. Move a dimension from **Columns** to **Rows** to insert the same data as a flat table, or add filters to reduce the members.

Excel supports up to 255 series in one chart. If the report needs more, Report Builder leaves the workbook untouched and shows the requested series count and Excel's limit. Filter the members that become series or move a dimension from **Columns** to **Rows** to reduce the number of series. Use **Table** to insert the complete result when it fits the cross-tab limits above.

If a workbook is opened while a different model is selected in the task pane, the `TESSALLITE.*` functions fail with a clear model-mismatch message instead of returning a number from the wrong model. Select the model named in the formula and refresh values.

The pane keeps warnings and errors in one bounded notification region above the working area. Messages can scroll there, but they do not cover report controls. A connection outage uses the persistent retry banner instead of adding a second permanent error message; the banner clears after recovery.

When you change projects or models quickly, the latest selection wins. An older request that finishes later cannot replace the visible model, the formula context, the cache, or the workbook recalculation target.

Hidden PivotTable backing sheets are still workbook data. Anyone with workbook edit access can unhide them, so do not share a workbook with people who should not see the data behind the pivot.

### Filtering Inside Report Builder

An object you drag into the **Filters** zone starts as a plain "equals" match. Click the filter chip to open the small editor and choose an **Operator** that fits what you are trying to do:

- **Equals / Not Equals** - keep or drop rows matching one value. Type `Acme, Inc.` as written to match that company.
- **Contains** - keep rows whose text includes what you type, anywhere in the value. Typing `VI` keeps both "VISA" and "VIP".
- **In Set** - keep rows matching any listed value. Separate values with commas, quote a value that contains a comma, and double any quotes inside it. For example, `"Acme, Inc.", Beta` matches two companies.
- **Greater Than / Less Than / At least / At most** - compare against a single value, such as a number or a date.
- **Date Range** - keep rows between a start date and an end date. Type the two dates in either order; if they are high-to-low, the add-in swaps them and tells you.

The label under the value box tells you what kind of value the column expects. If the model rejects a filter, the add-in shows the reason in plain words.

Use Is null or Is not null without a value. Is empty text matches only an empty string. At least and At most include the boundary value. When you switch from **In Set** with multiple values to **Equals**, choose one of those values before applying the filter. The filter chip and the worksheet's query details put quotes around values that contain commas.

Dimension filters select individual source rows before the result is grouped. Measure filters, such as `Total Fees > 10000`, test the grouped measure total after aggregation. Report Builder uses the aggregation in the deployed model and rejects measure types that cannot be filtered safely; it does not turn them into row filters.

### Using A Named List In A Zone

A saved **named list** can be used two ways:

- **Drag it into a zone**. The add-in saves a dynamic or advanced list by its identity and retrieves current members on every table refresh. If the model changes during refresh, the existing table stays in place. Refresh again after the new model loads. Fixed lists keep their selected keys. Reinsert older tables that stored only member names to enable dynamic refresh.
- **Insert as CUBESET**. This writes a live `CUBESET` formula into the sheet instead of a fixed list. The set is re-evaluated every time the workbook refreshes.

Report Builder asks the gateway to resolve advanced lists for zones. A zone needs complete membership on one flat dimension. When a list cannot be placed, the pane says why (access denied, membership incomplete, evaluation failed, not one flat dimension, or a blank member) and places none of its members. You can also insert the published CUBESET by name without a preview. If the bracketed MDX expression exceeds 255 characters, keep the text cell below the inserted formulas intact. CUBESET reads the expression from that cell. For a SQL list, choose the dimension for the keys when prompted. Keep the column to the right free. TESSALLITE.LISTREFS refreshes the member references there on recalculation, and CUBESET uses the corresponding CUBEMEMBER cells. This requires Excel with dynamic arrays. If the size changes, reinsert the list to resize the range.

Use **Insert as CUBESET** for a live `CUBESET` if the preview cannot return every member. The add-in refuses to apply an incomplete list.

For a fixed, short list that never changes, a plain drop is fine. See [Named-list MDX composition](named-list-mdx-composition.md) for how the formulas are built.

---

## KPIs Tab

The **KPIs** tab is the middle tab in the task pane. It shows all KPIs defined in the active model, evaluated live with their current value, status, and trend direction.

Each row names its status, such as **Good**, **Warning** or **Poor**, beside
the value. You do not need to tell colours apart to read it. **not evaluated**
means no status is available; it does not change the value shown.

When Tessallite returns no value for a KPI, the row shows the reason in place
of the value, for example **Restricted by row security** when your access
excludes the rows, or **Evaluation failed - check KPI expression and model
scope** when the KPI could not be computed. Hover over a shortened reason to
read it in full. **not evaluated** on a row without a value means Tessallite
gave no reason.

Every KPI card has two buttons:

- **Insert Table** - writes a mini-table at the active cell showing the KPI name, value, goal, status, and the numeric trend code in a column named `<kpi>_trend`.
- **Insert Chart** - creates a column chart comparing the current value against the target.

Single-cell KPI value, status and trend inserts in Report Builder use `TESSALLITE.KPI` by default. Multi-cell KPI layouts and named-list formula inserts may still use the advanced CUBE path when they deliberately need workbook OLAP formulas.

---

## You Always See The Published Model

The add-in shows you the **published** version of the model — the version someone deployed on purpose. It never shows work that is still in progress.

This matters most when a modeller is halfway through changing something. Imagine a colleague is rewriting the "Top 10 Customers" list and has it down to three names while they experiment. Nothing in your workbook changes. You keep seeing the ten names from the published version, because a half-finished edit is not a decision anyone has made yet. When they finish and deploy, your next refresh picks up the new list.

The same rule covers KPI names, descriptions, and definitions, and it applies everywhere the add-in reads: the KPIs tab, the named lists in the Report Builder, and the `TESSALLITE.*` formulas in your cells. It is the same rule Power BI, Tableau, and any SQL tool already follow, which is why the same number matches across all of them.

**If you are the modeller**, this is worth knowing, because your own drafts will not appear in Excel either. That is deliberate — the add-in is where people consume the model, not where you build it. Two things to do instead:

- To check your work in progress, use the **model builder** in the Tessallite web app. It shows live drafts, which is exactly what it is for.
- When the change is ready for everyone, **Save and then Deploy** the model. It appears in Excel on the next refresh.

There is a practical reason beyond tidiness. A formula for something unpublished cannot return a number anyway: the gateway that resolves it also serves the published version only, so a draft KPI offered in the pane would insert a formula that shows `#N/A` forever. Showing you only what actually works is the point.

### If you see "the published version of this model is unavailable"

This message means the add-in could not read the model's published version — not that your connection is down. The add-in stops rather than showing you unpublished figures, because a number nobody approved is worse than no number.

Ask a modeller to open the model in the web app and deploy it again, then refresh the pane. If it keeps happening, send them the model name and the exact message.

---

## Ask Tessallite

The **Ask** panel is the conversational agent inside Excel. Type a question in plain language; the answer streams back as it is generated, with the supporting query and a judge verdict on answer quality. Use the **insert** action to drop the answer text, the result table, or a chart onto the sheet.

**Insert Chart** puts the same chart on the sheet that you see in the
answer: the same kind of chart, the same axis, the same lines or bars, and
the same values. The add-in does not build its own chart from the numbers.
If the answer shows only a table, or a single number, there is no chart to
insert, and the add-in tells you so. The column headers on the sheet are the
field names from the model, the same names you see in the Report Builder and
in the PivotTable field list.

Categories keep their labels in the chart. The backing table stores numbers,
Boolean values and supported dates using native Excel cell types so you can
sort and filter by those values.

**Insert PivotTable** writes a verified complete answer result to a hidden
sheet and builds a native Excel PivotTable over it. The answer's dimensions
become the Rows and its measures become the Values, under the same field names
from the model. Partial or unknown results are blocked because a PivotTable can
otherwise make a bounded subset look like the whole answer. If something goes
wrong, the reason is written to the Diagnostics panel.

### Complete, Preview, Partial, And Unknown Results

The notice beside an answer describes the result, not the size of the chat
window:

- **Complete** means the authorized and filtered question was fully answered.
- **Preview** means the result is complete but the pane shows only some rows.
- **Partial** means a system row limit excluded more matching rows.
- **Unknown** appears on older saved answers that predate completeness tracking.

For a representable query, **Insert Table** requests a separate governed Excel
extract when the pane contains only a preview or the Agent result reached its
limit. If the Excel extract reaches its own configured maximum, Tessallite still
inserts the valid rows. A visible status is written outside the business-data
Table and the result identity is retained in workbook metadata. The status is
not inserted as a fake data row or column.

An explicit top-N remains complete when all requested rows are returned. The
add-in never uses a partial label to excuse changed filters, model, persona, or
calculation semantics. An unrepresentable query or a compound answer is
blocked. Charts and local PivotTables require a verified complete result.

If the answer has a calculated column, an "only the rows where..." condition,
or combines several queries (a compound answer), the add-in cannot run that exact question again by
itself, so it refuses to insert and says so in a message. Nothing is inserted
when this happens. This protects you from a table that silently misses the
calculation or the filter. Ask the question again in a fresh chat, or ask a
modeller to add the calculation to the model so every answer includes it.

The agent honours the model's glossary, row security, and the persona you have selected, so it will not surface data you are not permitted to see.

The model shown in the add-in's selector is the model the agent answers from. If that model is not enabled for the agent in the project, the answer says so; ask a modeller to enable it under Agent Setup, or pick an enabled model.

Click **Stop** at any point to cancel the current stream, including after text has started arriving. Late events from that stopped request cannot replace the partial response or alter a newer request. A saved conversation that contains a visual keeps its table, chart, PivotTable, and pop-out actions after the conversation is reopened.

In the task pane, copying a preview or partial table puts **Partial result**
above the column headers in the clipboard text. A chart image exported from the
pane carries that label when the answer is partial, the chart shows a preview,
a series is hidden, or the chart is zoomed to a selection.

### The answer window

The task pane is a narrow strip down the side of the workbook, and Excel gives
add-ins no way to widen it. A wide table or a dense chart is therefore always
cramped in the pane, no matter how the pane itself is arranged. The **pop-out**
control on an answer, and the **maximise** control on its Visual panel, both
open the answer in a separate resizable window that can fill the screen.

The window shows whichever the answer is: a chart if the answer drew one, the
result table otherwise. It carries three controls in its top-right corner.

**Save** and **Copy** require a verified complete result. If the window has
only preview rows, a partial result, or a result of unknown completeness, it
explains why those controls are unavailable. For a supported query,
**Insert Table** in the task pane can request a separate governed extract.
If a chart falls back to a table, the window must verify the governed rows
and columns before it can export that table. When chart limits, zoom, or legend
selections hide part of a complete result, the saved or copied image includes
a **Partial chart** label.

**Save** offers the formats that suit what is on screen. A table can be saved as
**Excel**, **CSV**, or **TSV**; a chart as **SVG** or **PNG**. Every table
export carries its column headers, so a saved file is readable on its own rather
than a rectangle of anonymous numbers.

Saved and copied tables include a source footer. Chart images carry the same details above the chart. These identify the answer, model and persona when available, the filters and sort order when known, the result status and the time the window opened.

CSV files use UTF-8 with a byte-order mark. When the Office locale uses a decimal comma, the column separator is a semicolon. Otherwise it is a comma. If the answer exceeds an Excel worksheet limit or a cell exceeds 32,767 characters, save as CSV or TSV.

CSV exports add a leading tab inside quoted fields for formula-like text and
for captions and text values that Excel could convert, such as `2.0`,
`0042`, and `TRUE`. TSV and plain-text Copy use a leading apostrophe for
these values and double an existing leading apostrophe. A text reader can show these prefixes
as part of the field. TSV downloads use double quotes as the text qualifier
when imported as tab-delimited data.
When importing CSV or TSV into Excel, select the file's delimiter and set
identifier columns to **Text** to preserve leading zeros. Use **Text** also
for columns whose exact decimals exceed Excel's numeric precision or range.
Use **Save as Excel** when you need a workbook with exact captions and mixed
text, number, and Boolean cells in the same column.

Saving a table as **Excel** does not download a file. It opens the result as a
new workbook in Excel, where you keep it with Excel's own **Save** and put it
wherever your own filing conventions require. That is usually what you want:
the result arrives as a live workbook you can immediately extend with formulas
or a PivotTable, and nothing lands in a downloads folder to be tidied up later.
On an Excel version too old to open a workbook this way, the same content is
downloaded as an `.xlsx` file instead.

The Excel export stores exact decimals as numeric cells when they fit Excel's
15-significant-digit precision and worksheet range. Values that exceed either
limit keep their original digits in text cells, which Excel's `SUM` ignores.

**Copy** puts the answer on the clipboard in the form the destination expects. A
table is copied both as a grid and as plain text, so pasting into a sheet gives
you real cells with a header row, while pasting into an email or a chat message
gives readable text. A chart is copied as an image, ready to paste into a
document or a slide.

You can copy or save verified complete answers that lack column types. Excel
workbook exports preserve their string values as text, including numeric-looking
identifiers. Ask the question again to export decimal measures as numeric cells
when their values fit Excel’s precision and range.

**Close** returns you to the task pane. The conversation is untouched; the
window is only a larger view of an answer that is still there.

A practical note on why the export controls live in this window rather than in
the task pane: browsers restrict file downloads and image clipboard writes
inside an embedded pane, and Office task panes are embedded. The separate window
is a full browser window, where both work reliably.

---

## CUBE Formula Wizard

Leave the target blank to insert at the active cell. Use More members to page through an optional filter. If no members are available, choose None or another dimension. It generates live-connection cube formulas, such as `CUBEVALUE` and `CUBEMEMBER`, for a measure sliced by chosen dimension members. These formulas require the workbook's `Tessallite` connection to use the server URL and catalog the Live Connection Wizard shows for the current model/persona/group, confirmed in that wizard. The add-in refuses the insert when the workbook records its connection for another selection; a pane change does not rewrite an existing connection. Use this mode when you deliberately want Excel's native XMLA engine. For normal add-in inserts, use the connectionless value and local PivotTable paths.

---

## Drill-through

Select a result cell and open the **Drill-through** panel to see the contributing fact rows. Choose a hierarchy to expand or show the detail rows. Drill-through respects row security and persona scope. When Tessallite refuses a drill, for example because your access leaves none of its detail columns, the panel shows the reason instead of an empty grid. When no hierarchy steps down from the cell (a grand total, a dimension without a hierarchy, or a cell already at the lowest level), the panel asks for the cell's contributing detail rows directly. When more rows match than the panel received and Tessallite cannot continue the result in a stable order, the panel says so instead of offering more rows. Choose **Insert loaded rows at active cell** to copy all pages loaded so far into the current sheet. The footer identifies the model and persona and marks the extract as partial if more rows match, even when no further page is available. To update this snapshot, drill from the original cell again.

Drill-through starts from the **Drill through selected cell** control in the pane header, on a cell of a table the add-in inserted or on a `CUBEVALUE` formula. It works on tables inserted from the Report Builder and on tables inserted from an Ask Tessallite answer: each carries the measure and dimension mapping of the result it came from. A `CUBEVALUE` formula can be drilled only when its first argument is the text `"Tessallite"`; a formula that names another workbook connection, or takes its connection from a cell, is refused, because its value may come from another model.

In inserted tables, a missing dimension value appears as `(null)` and an empty text value appears as `(empty)`. Literal values such as `(null)` have a leading backslash so they still select their own rows. For example, drilling Revenue beside `(empty)` selects rows with empty text in that dimension. If an older table has a blank dimension cell and Excel cannot recover its original value, reinsert the table before drilling.

A cross-tab table — one built with a field on **Columns** — cannot be drilled. Its headers combine a column member with a measure (for example `Q1 - Revenue`), so a cell does not identify a single measure. Insert the same report without a field on Columns to drill through it.

---

## Persona Switcher

The persona switcher sets the active persona for task-pane requests and TESSALLITE functions; paired group selection constrains the same context. Existing native CUBE connections retain their independent declared scope. Selecting a persona applies that audience's allowed measures and dimensions, default filters, and row-level security. Queries run through the persona-scoped execution path.

---

## Custom Excel Functions

The add-in registers connectionless worksheet functions under the single `TESSALLITE` namespace. These functions use the add-in sign-in session, so the task pane must be signed in and a model selected before custom functions will work. Existing workbooks that use the retired short namespace must be updated to `TESSALLITE.*`; the add-in does not publish a second namespace. When Excel recalculates many formulas together, they share one batched snapshot of the selected profile, model, persona and optional fact-group context. Each open workbook keeps its own connection, model and persona: its formulas use the choice made in its own Tessallite panel, whatever another open workbook uses, also when Excel recalculates every open workbook. If the workbook's session cannot be restored, the cell shows a specific error within 25 seconds instead of staying at `#GETTING_DATA`. Opening the pane or signing in remains neutral; the recovery warning appears only after a `TESSALLITE.*` formula attempt lacks a current runtime acknowledgement, and a successful acknowledgement clears it. Native CUBE formulas do not start this custom-functions check.

### TESSALLITE.VALUE

```
=TESSALLITE.VALUE("model_slug", "measure_name")
=TESSALLITE.VALUE("model_slug", "measure_name", "region_code", "EU")
```

Returns a governed measure value, optionally filtered by dimension member values. Calls are batched for recalculation, so a sheet with many value cells does not send one request per cell.

Each filter dimension requires a non-empty value. If you omit the value or supply empty text (`""`), the formula returns `#VALUE!`.

### TESSALLITE.KPI

```
=TESSALLITE.KPI("model_slug", "kpi_technical_name", "value")
=TESSALLITE.KPI("model_slug", "kpi_technical_name", "goal")
=TESSALLITE.KPI("model_slug", "kpi_technical_name", "status")
=TESSALLITE.KPI("model_slug", "kpi_technical_name", "trend")
```

Returns one KPI property. The second argument must be the KPI's exact technical name as shown in the KPI library, with the same capitalisation as the model; display names are presentation labels and are not matched. A formula written with a display name returns an unknown KPI error. A name that is the technical name of one KPI and the display name of another returns #N/A with a message that names the clash, because Excel cannot tell which KPI you mean; ask a modeller to rename one of them. A missing or ambiguous name returns #N/A. Accepts value, goal, status, or trend. For `shipping_cost`, Insert Trend labels the item `shipping_cost_trend`; the cell contains the numeric code, and Static mode writes it once. `trend` returns `1` (improving), `0` (stable), or `-1` (declining), or #N/A when unavailable. PivotTables use the same trend codes. Status returns `1`, `0`, or `-1`, so Excel icon-set formatting can use it. A failed calculation returns a cell error. When a KPI in a static Report Builder scorecard fails its calculation, the add-in reports which KPI failed and stops the insert.

### TESSALLITE.MEMBERVALUE

```
=TESSALLITE.MEMBERVALUE("model_slug", "measure_name", "dimension_name", "member_value")
=TESSALLITE.MEMBERVALUE("model_slug", "measure_name", "dimension_name", "", TRUE)
```

Returns one measure for one dimension member. Use it for small hand-built schedules where a full PivotTable would be too much. Both VALUE and MEMBERVALUE accept number and date cells. Excel reports an error when a whole-number measure exceeds its safe integer range. The add-in checks KPI values and goals before inserting a block. Fractional decimals can round to the nearest Excel number. Use an empty string (`""`) for the empty-text member. To select SQL NULL, pass an empty string and add `TRUE` as the fifth argument. Text such as `"(blank)"` or `"NULL"` selects that literal text.

### TESSALLITE.LISTVALUE and TESSALLITE.LISTMEMBERVALUE

```
=TESSALLITE.LISTVALUE("model_slug", "measure_name", "dimension_name", A2)
=TESSALLITE.LISTMEMBERVALUE("model_slug", "measure_name", "dimension_name", A2)
```

Use these list-aware functions when a formula selects a member spilled by `TESSALLITE.LISTBYID` from a SQL Named List. They take the same arguments as `TESSALLITE.VALUE` and the first four arguments of `TESSALLITE.MEMBERVALUE`, and read every member value as a spilled list identity: SQL NULL selects the SQL NULL member with `IS NULL`, empty text selects the empty-text member, and literal text selects its original text even when it begins with `~TessalliteKey:v1:~`. Ordinary text and a literal word such as `NULL` select their own member. Calls are batched, matched and retried with these same identities.

`TESSALLITE.VALUE` and `TESSALLITE.MEMBERVALUE` keep their literal argument behaviour: they do not decode a reserved-prefix key, so an existing formula passing literal text that begins with `~TessalliteKey:v1:~` still selects that literal member.

### TESSALLITE.LISTBYID and KPI ID functions

The published ID-based functions use the same namespace: `TESSALLITE.LISTBYID`, `TESSALLITE.KPIVALUE`, `TESSALLITE.KPIGOAL`, and `TESSALLITE.KPISTATUS`. `LISTBYID` returns a named set's members as a spilled array where the Excel version supports dynamic arrays.

For SQL Named Lists, `LISTBYID` returns member values as text. Empty text stays empty, and long numbers retain every digit. SQL NULL and literal values beginning with `~TessalliteKey:v1:~` use typed worksheet keys so each member stays distinct when spilled. Pass the spilled cell itself to `TESSALLITE.LISTVALUE` or `TESSALLITE.LISTMEMBERVALUE`, which decode the member identity into the governed NULL or text filter. MDX sets return display captions.

When `LISTBYID` shows `#N/A` with a reason, the list could not be read. Read
the cell's message. Examples include:

- A list saved without its definition. A modeller opens it in the list editor of the web application, completes the definition and saves, then saves and deploys the model. Model Health shows an alert that names each such list.
- An advanced list, written as an expression only. The add-in does not evaluate expressions. Use the list in a PivotTable over the XMLA connection, or with **Insert as CUBESET**.
- A list that exceeds the preview limit. The error gives the total number of members and the number the preview could retrieve.

A list that is truly empty returns no members. Excel may show `#CALC!`
because the returned array is empty. That is different from a list that could
not be read; no made-up member is added to fill the cell.

### Retired namespace

The historical short namespace is not a shipped namespace. Replace those formulas with the equivalent `TESSALLITE.*` function before opening the workbook in a supported Excel host.

### Caching And Refresh

Custom functions cache results for 60 seconds. To force a fresh evaluation, open the Report Builder toolbar's **Refresh** menu and choose **Refresh**. This clears all caches and asks Excel to recalculate the workbook so every `TESSALLITE.*` formula fetches a fresh value. The confirmation says the recalculation was requested; each cell updates when its value returns. If the request fails, an error message with a **Retry** action stays on screen and existing values are left unchanged. The menu item is unavailable while a refresh request is in progress. A confirmed persona or fact-group switch, switching connection profiles, and signing out also invalidate the affected caches.

The add-in always asks for current data. It has no setting for an "as of" date or a maximum age, so every value, inserted table and refresh is answered with the latest data Tessallite serves for your persona. To state a different freshness, use the REST query API; see [Freshness](../querying/freshness.md).

### Refresh Sheet Data

The **Refresh sheet data** item in the Report Builder's **Refresh** menu re-runs every Tessallite-inserted table on the active worksheet. It reads each table's stored query and re-executes it against the current session and persona. Tables that belong to a different project or model than the one currently selected are skipped with a reason. Tables whose column structure has changed since insertion are also skipped to prevent data corruption.

For tables that combine measures across fact groups, refresh keeps the existing headers when the shared dimensions and their grain match the saved table. If an older table has no saved dimension identity, re-insert it from Report Builder to enable refresh.

When a table grows or shrinks, its attribution line (the small grey "Source: Tessallite ..." row underneath it) moves with it. The line is rewritten for the refresh just performed: its time, its result status, and the persona the refresh ran under. If the refreshed result is partial, the line is marked **PARTIAL DATA** in red and the table is listed under **Refreshed with warnings**; if a later refresh is complete, the marker is removed. If you refresh as a different persona than the one the table was inserted with, the line and the table's saved details name the new persona.

If your current access does not allow any rows of a table's data, Tessallite does **not** write zeros or blanks into it. The table is left unchanged and listed under **Skipped** with a permissions reason; its values are from the previous refresh, not a result for your current access.

Excel must support ExcelApi 1.15 to identify PivotTable sources. Tessallite refreshes a PivotTable only when Excel confirms that its source is a local table just updated. If Excel cannot identify sources, one warning asks you to refresh dependent PivotTables manually. If a confirmed dependent PivotTable fails to refresh, its name appears under **Refreshed with warnings**. Updated tables keep their new values. To refresh a PivotTable manually, select it and choose **PivotTable Analyze > Refresh**.

If a table needs to grow but the cells directly beneath it are not empty - your own note, a subtotal, or a second block of data - Tessallite does **not** refresh that table. It leaves everything exactly as it was and tells you which table was affected, so nothing of yours is overwritten. Clear or move those cells and refresh again.

**Show details.** If any table was skipped, or refreshed with a warning, a **Show details** link appears under the buttons. Open it to see exactly which table was affected and why. Some reasons are temporary - for example, if something else in Excel was still working on the same cells, or if Excel would not hand back a table's saved query details that time, the table is left untouched and simply clicking **Refresh sheet data** again will usually pick it up. A table on a protected sheet is listed under **Skipped** and not changed; unprotect the sheet and refresh again. A temporary problem is always named in the list; a table is never dropped from the count without a reason. A table listed under **Skipped** was not changed. A table listed under **Refreshed with warnings** needs a look: it may have its new numbers with something else left incomplete, or - rarely, if Excel reported an error part-way through - a mix of old and new rows. The reason next to each table says which.

### Insert Mode (Live vs Static)

The **Live** checkbox (checked for live formulas, unchecked for static values) in the Report Builder toolbar controls single values and KPI scorecards:

- **Live** (default): inserts a `TESSALLITE.VALUE(...)` or `TESSALLITE.KPI(...)` formula. The value refreshes automatically on workbook recalculation.
- **Static**: fetches the current value once and writes it as a plain number. The cell does not update automatically. If your row-level security grants you no rows for the measure, nothing is written and a message explains the permission restriction; a zero is written only when the permitted result is zero.

An empty static measure leaves your cell unchanged and displays a message. Report Builder inserts a live scorecard as formulas or a static scorecard as a snapshot of the evaluated values. The toggle also applies to the single-cell value, status and trend KPI inserts. It does not change ordinary table, chart or explicit CUBE formula inserts.

### Error Messages

| Cell text | Meaning |
|---|---|
| `#ERROR: Not signed in...` | Open the Tessallite task pane and sign in first. |
| `#ERROR: No model selected...` | Select a project and model in the task pane. |
| `#ERROR: Excel could not read the Tessallite session context...` | Re-open the Tessallite panel and recalculate. If the message remains, restart Excel. |
| `#ERROR: Formula model does not match...` | The formula names one model while the task pane has another model selected. Select the formula's model and refresh. |
| `#ERROR: Session expired...` | Your JWT has expired. Re-open the task pane and sign in again. |
| `#N/A` | The measure or KPI property is not available for that cell. |

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Add-in icons appear black or the pane is blank | Loaded over plain HTTP, or the certificate is not trusted | Reach the add-in over `https://` and trust the development certificate, then reload. |
| "Sign in failed" | Wrong tenant slug, or the deployment URL in the manifest is unreachable | Confirm the tenant slug and that the add-in host URL in the manifest resolves from your machine. |
| A measure is missing from the library | Your persona or role excludes it | Switch to a persona that includes the measure, or ask your modeller to grant access. |
| Numbers differ from the web app | An older sheet result predates a model change, or a formula was calculated while another model was selected | Re-run the report, or select the model named in the formula and click **Refresh values**. |
| `#N/A` or `#NAME?` in every native CUBE formula | Excel cannot find or open the workbook connection | In Live Connection, confirm the connection for this selection is named `Tessallite`. |
| `#N/A` in cube formulas that worked before, after the server was busy or away | Excel remembers the failed answer. Pressing **F9** does not ask the server again. Example: a cell showed 12,000 yesterday and shows `#N/A` today, although Tessallite works again. | Select **Data > Refresh All**. Excel asks the server again and the number comes back. |
| "The filter on ... selects ... members. The limit is 1,000." | The filter names too many members of one field. Example: you leave out 1 of 12,000 products, so the filter names the other 11,999. | Filter on a higher level, use a condition such as "greater than", or remove the filter. See [Filters with many members](../concepts/known-limitations.md#filters-with-many-members). |
| `#NAME?` for every TESSALLITE formula | Excel has not loaded the add-in's functions in this session | Re-insert the add-in from **Insert > My Add-ins > Shared Folder**. A plain Excel restart is not always enough. |
| The PC setup script, or a client such as Power BI or curl, reports "the revocation status is unknown" or `CRYPT_E_NO_REVOCATION_CHECK` | Windows checks whether the server certificate was revoked, and the certificate or the server's revocation list cannot be found. This can start after a Windows update | Ask your administrator to renew the local certificates (`deploy/local/generate-local-certs.sh`, then redeploy), copy `tessallite-local-ca.crl` into the share's `certs` folder, and run `1-setup-this-pc.cmd` again. |
| The PC setup script says "Excel can show only one shared folder in its add-ins menu" | Another add-in already uses that one place. If two shared folders were marked, Excel would remove all its trusted folders at the next start, without a message. The setup script therefore stops and leaves the other folder as it is | Ask your administrator to copy the Tessallite manifest into the folder Excel already shows, under a new name such as `tessallite.xml`. Or clear **Show in Menu** for that folder in **File > Options > Trust Center > Trust Center Settings > Trusted Add-in Catalogs**, close Excel and run the script again. Excel then removes the add-ins that came from that folder, so choose the first way if you still need them. |
| The pane works but every formula shows `#VALUE!` after a few seconds, and the server is on `localhost` | Excel cannot reach the server, or does not trust its certificate | Ask your administrator to run the PC setup from the add-in share, which installs the server's certificate authority. |
| A cell sits at `#GETTING_DATA` for 30 seconds and then shows "Request timed out" | The request never reached the server. The server is stopped, or a firewall blocks it | Check that the server address in the connection profile opens in a browser on the same PC. Type `=TESSALLITE.DIAG()` to confirm: `FETCH=FAIL` means the server was never reached. |
| A formula reports that Excel could not read the Tessallite session context | The add-in could not restore this workbook's session within 25 seconds | Re-open the Tessallite panel and recalculate. Run `=TESSALLITE.DIAG()`; `CTX=TIMEOUT` means the session was not restored, while `CTX=ERR:<code>` identifies another failure. If it remains, close and restart Excel. |
| The add-in half-works: formulas respond but the ribbon button is gone, or the reverse | The Office add-in cache has become inconsistent after repeated add and remove cycles | Close Excel, delete the contents of `%LOCALAPPDATA%\Microsoft\Office\16.0\Wef`, reopen Excel, and re-insert the add-in. Sign in again afterwards — clearing the cache also clears the saved session. |
| A KPI or named list you just created is not in the pane | It has not been deployed yet. The add-in shows the published model only | Save and Deploy the model in the web app, then refresh the pane. To check the draft itself, use the model builder. |
| A cell shows "Published model unavailable" | The model's published version could not be read | Ask a modeller to deploy the model again, then refresh. The add-in stops here on purpose rather than showing unpublished figures. |
| A cell shows "Row-level security: your permissions grant you access to no rows for this query" | Row security applies to you and grants you no rows for this slice. This is a governed answer, not a fault | Ask your administrator for the access you need. The add-in refuses to write the `0` a count-shaped measure returns under a denial, because a zero in a spreadsheet reads as a fact about the business. |
| A cell shows "Unknown column: '<name>' in model '<model>'" | The model does not publish a measure by that name — most often a spelling difference, or a measure that exists in the draft but has not been deployed | Check the name in the pane's measure library, or ask a modeller to deploy the measure. Measure names are the technical names shown in the library, not the display names. |
| A cell shows "Time-comparison measure '...' needs a date field on the report" | The formula asks for a year-to-date, prior-year or growth measure with no period to calculate it for. A filter on the date is not a period. | Use the report builder and put a period of the measure's date (its year or month) on the report, then add the measure. See [Configure Time Variants](../modelling/configure-time-variants.md). |

Tip: type `=TESSALLITE.DIAG()` in any cell to see the add-in's own health
report — whether storage works, which model is selected, whether a server is
set up, and whether that server answers. It does not print your sign-in token
or server address. The check
uses the same two-second context-read ceiling as formulas. Include this text
when you contact support.

---

## Related

See the [supported-function reference](../modelling/function-reference.md) for complete lists, worked examples and the rules for each expression type.
The [channel comparison](../modelling/function-reference.md#function-support-by-channel) separates Excel Ask expressions, native XMLA formulas and `TESSALLITE.*` worksheet retrieval functions.

- [Step-by-step Excel Add-in Scenarios](../analyst-guides/excel-add-in-scenarios-step-by-step.md)
- [Excel PivotTable Features](excel-pivottable-features.md)
- [Connect Excel via XMLA](../getting-started/connect-excel.md)
- [Agent Chat](../agent/agent-chat.md)
- [Configure Personas](../modelling/configure-personas.md)

---

<- [Excel PivotTable Features](excel-pivottable-features.md) | [Home](../index.md) | [Named List MDX Composition ->](named-list-mdx-composition.md)
