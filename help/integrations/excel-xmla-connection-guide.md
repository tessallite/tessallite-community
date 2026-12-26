---
title: "Excel XMLA Connection Guide"
audience: analyst
area: Integrations
updated: 2026-09-20
---

![Excel Data Connection Wizard — server credentials step.](../assets/screencaps/connect-excel-wizard.png)

## What this covers

Detailed connection reference for Microsoft Excel connecting to Tessallite via the XMLA endpoint on port 8080. For a shorter introduction, see [Connect Excel via XMLA](../getting-started/connect-excel.md).

---

## Prerequisites

Native Excel PivotTables connect to Tessallite's XMLA endpoint using the **OLE DB Provider for Analysis Services** (MSOLAP) — a Microsoft component, not part of Tessallite. Most machines with a full Office/Excel installation already have it, but it is not guaranteed on every machine or every Office channel.

Before connecting, confirm the provider is present: **Data** → **Get Data** → **From Other Sources** → **From Analysis Services** should show the connection wizard without any "provider not found" error at the very first step. If it does not, download and install the current **OLE DB Driver for Analysis Services** from Microsoft (search "OLE DB Driver for Analysis Services download"), matching your Excel's bitness (64-bit Excel needs the x64 driver). Run the installer as Administrator, and reboot if one is pending — a partial or non-elevated install is the most common cause of the driver appearing to install but the connection still failing (see Troubleshooting below).

---

## XMLA endpoint details

| Parameter | Value | Notes |
|-----------|-------|-------|
| URL | `http://HOST:8080/api/v1/xmla/` or `https://HOST:8080/api/v1/xmla/` | Must include the `/api/v1/xmla/` path and the trailing slash — the connection wizard does not accept the URL without it. Use the published URL supplied by your System Administrator. |
| Authentication | HTTP Basic | Tessallite email and password or personal access token. Basic credentials are readable by anyone on the network path unless the connection uses TLS. |
| Catalog | `tenant__project__model` (e.g., `acme__alpha__sales`) | Use the full name shown in the list. The list shows the published model views available to you. The name combines the tenant, project and model because a model name repeats across projects. |
| Protocol | XMLA 1.1 | Standard Analysis Services protocol. |
| Cube / Persona | Same name as the catalog, with `__<persona>` for a persona view | Selected from the cube list after connecting. A persona view (e.g. `acme__alpha__sales__technical`) shows only what that persona is allowed to see. |

### Choosing `http://` or `https://`

The gateway serves XMLA using one scheme selected at startup by
`GATEWAY_XMLA_TLS_ENABLED`:

- `GATEWAY_XMLA_TLS_ENABLED=false` — the
  listener serves plain HTTP, for example
  `http://localhost:8080/api/v1/xmla/`.
- `GATEWAY_XMLA_TLS_ENABLED=true` — the listener serves TLS, for example
  `https://localhost:8080/api/v1/xmla/`, and its certificate and key must be
  configured.
- A load balancer or reverse proxy may terminate TLS before forwarding to a
  plain-HTTP gateway. In that case the client still uses the proxy's published
  `https://` URL.

This is not a formatting preference. Authentication is HTTP Basic, so a
plain-HTTP connection to a remote gateway puts your username and password on
the network in a trivially readable form. The machine where Excel runs does
not determine the scheme; the deployment setting and published URL do. A
plain-HTTP listener does not answer `https://`, and a TLS listener does not
answer `http://`.

### When the gateway runs in a container on your own machine

When Excel and a Docker Desktop gateway run on the same Windows machine, use
the published gateway machine name. With HTTPS, the name must match the
certificate. Using the container's loopback address can cause Excel's
connection wizard to stall.

---

## Connect Excel to Tessallite

1. Open Excel.
2. Go to **Data** → **Get Data** → **From Other Sources** → **From Analysis Services**.
3. In **Server name**, enter the published XMLA URL, including the trailing slash.
4. Under **Log on credentials**, select **Use the following User Name and Password**.
5. Enter your Tessallite email and password or personal access token.
6. Click **Next**.
7. In the **database** dropdown, choose the full catalogue name. A base model is named `tenant__project__model`. A persona view appends its persona slug. A [fact-group view](excel-fact-group-catalogues.md) appends the group slug.
8. Select the matching entry from the cube list.
9. Click **Next**, then **Finish**.
10. In **Import Data**, select **PivotTable Report** and click **OK**.

A PivotTable is inserted. The field list on the right shows the model's dimensions and measures.

### Name the connection `Tessallite` to use cube formulas

Excel names the new connection after the server and model. Cube formulas written
by the Tessallite add-in — `CUBEVALUE`, `CUBEMEMBER`, `CUBEKPIMEMBER` — all refer
to a connection named exactly `Tessallite`, and return `#N/A` if no connection
has that name. The PivotTable keeps working either way, so this is easy to miss.

1. Go to **Data** → **Queries & Connections** → **Connections** tab.
2. Right-click the new connection → **Properties**.
3. Set **Connection name** to `Tessallite` (capital T, no spaces) and click **OK**.
4. On the **Definition** tab, confirm the catalogue is the full name you selected.

One workbook connection points at one model. A formula that names a measure from
a different model returns `#N/A`.

### Verify the connection before relying on it

Completing the setup instructions does not prove that Excel created a usable
native connection. The Tessallite task pane cannot inspect Excel's native
workbook connections.

The model and persona saved in the add-in are separate from the native XMLA
connection. Changing either value in the task pane does not rebind an existing
workbook connection. Check the connection name and catalog in Excel whenever you
change model or persona.

1. In the add-in's **CUBE Formula Wizard**, insert a `CUBEVALUE` for a measure
   whose total you already know. The wizard uses the required `Tessallite`
   connection name.
2. Confirm the formula returns the expected number, not `#NAME?`, `#N/A`, or a
   different total.
3. Select **Data** → **Refresh All** and confirm the same expected number remains.

Only treat the native connection as ready after these checks pass.

---

## Create a PivotTable

Before relying on the connection, check its catalog in Excel's connection
properties. The pane's model/persona selection does not rebind the native XMLA
connection. Setup instructions alone cannot verify it. Insert a CUBEVALUE for a
known measure total using the CUBE Formula Wizard, confirm the expected number,
then choose Data > Refresh All and confirm it again. Only then treat the native
connection as ready.

Drag dimensions to Rows or Columns and measures to Values. Excel sends MDX queries to Tessallite, which routes them to the fastest available source.

---

## Supported PivotTable features

| Feature | Status | Notes |
|---------|--------|-------|
| Expand / collapse hierarchies | Supported | Click +/- on row/column headers. Works with all hierarchy types. |
| Subtotals and grand totals | Supported | SUM, COUNT, DISTINCT COUNT, MIN, MAX, and source-weighted AVG values render at the visible nested PivotTable grains. A failed required grain returns a query error rather than partial totals. |
| Show Values As | Supported | % of Grand Total, % of Parent, Difference From, % Difference From, Running Total, Rank (Largest/Smallest), Index. |
| Calculated measures | Supported | Excel does not offer **Insert Calculated Field** on an Analysis Services connection. Use **PivotTable Analyze > OLAP Tools > MDX Calculated Measure** for arithmetic expressions, ratios, and IIF conditionals over existing measures. |
| Value Filters (Top 10, >=, etc.) | Supported | Right-click a field > Value Filters. Top N, Bottom N, and comparison operators. |
| Label Filters (Contains, etc.) | Supported | Subselect-based member filtering. |
| Date periods | Supported | Use the calendar hierarchy of a date in the **Time** folder of the field list (Year, Quarter, Month, Day) rather than Excel's date grouping. A Timeline filters a date range. |
| GETPIVOTDATA | Supported | Cell formulas that reference specific PivotTable intersections. |
| Number Formatting | Supported | FORMAT_STRING from model definitions flows through to all cells including subtotals and calculated members. |
| Manual Member Selection | Supported | Filter dropdowns on row/column fields. |
| Custom Grouping | Supported, with limits | Select items of a non-date field, right-click > **Group**. Excel declares a private grouped view for its connection; Tessallite works out each group again from the source rows of its items, over your current persona model, and puts the items outside every group under one **Other** row. Top and bottom value filters on a grouped field are refused, and very large fields or complex selections can be refused. See [Grouping items](excel-pivottable-features.md#grouping-items). |
| Custom groups in MDX or cube formulas | Supported, with limits | An `Aggregate({members})` member over explicit members of one field or of one level of a declared hierarchy. Several groups of one field can be shown together; a group beside individual members in the same set is refused. |
| Calculated Items | Not available in Excel | Excel does not offer **Insert Calculated Item** on an Analysis Services connection. To combine items, use Custom Grouping above or **OLAP Tools > MDX Calculated Member** with an `Aggregate({members})` formula, placed at the top of the field. The member can stand beside other fields, on rows or on columns: every total of those fields is worked out over all items of the member, also for averages and distinct counts. **Show Values As** percentages of the grand total or of the member's own field include it; ranks, differences and percentages that compare the other fields leave it empty or are refused. Below one item of a hierarchy, for example a pair of cities below one country, select the items and use **Group Selection**. Other member formulas on a dimension are not supported; use an MDX calculated measure or ask your modeller for a calculated measure in the model. |

### Groups and calculations last for one connection

Groups, MDX calculated measures and MDX calculated members are not added to the model and nobody else sees them. Tessallite keeps each definition only for the connection that declared it, and forgets it when the connection ends or expires. The workbook keeps its own copy: when a saved workbook connects again, Excel must declare the definitions again before Tessallite can answer them, and every answer is worked out again over your current model and access. After reopening a saved workbook that uses groups, refresh it and check one known group total before relying on it.

---

## Refresh data

Right-click anywhere in the PivotTable and select **Refresh** to re-query Tessallite.

To set automatic refresh: **Data** → **Queries & Connections** → right-click the connection → **Properties** → **Usage** tab → enable **Refresh every N minutes**.

### Saved workbooks and credentials

Excel does **not** store your password inside the `.xlsx` file — only the username and server URL are saved. When you reopen a saved workbook (especially after **Enable Content**), Excel may prompt again for password and catalog via **Microsoft's native MSOLAP connection dialog** (this is Excel/OLE DB UI, not Tessallite).

On some Windows setups that dialog opens **minimised or behind the Excel window**. If Refresh appears to hang with an hourglass and no error:

1. **Alt+Tab** or **minimise Excel** to find the hidden credential dialog.
2. Re-enter password and catalog, then click OK.
3. On first connect, save the password if Excel offers it (Windows Credential Manager), so reopen skips the prompt.

---

## Manage connection properties

1. Go to **Data** → **Queries & Connections**.
2. Right-click the Tessallite connection → **Properties**.
3. **Definition** tab: modify connection string and command text.
4. **Usage** tab: set refresh intervals and open-file behavior.

---

## Troubleshooting

| Problem | Likely cause | Fix |
|---------|-------------|-----|
| Cannot connect / "Unable to connect" | Wrong URL format or port blocked | Verify the URL includes `/api/v1/xmla/` and its required trailing slash. Select `http://` or `https://` from `GATEWAY_XMLA_TLS_ENABLED` and any reverse-proxy configuration, then test the published URL with `curl -v`. |
| Cannot connect, host confirmed running | Scheme does not match how the gateway is published | Check `GATEWAY_XMLA_TLS_ENABLED` and any reverse proxy. A TLS listener does not answer `http://` and a plain-HTTP listener does not answer `https://`. Confirm the published URL with your System Administrator. |
| "Catalog not found" | Wrong catalog name, or an older workbook saved a short name: a bare model name such as `sales`, or a model and persona joined by `_` such as `sales_analyst`. Short names are no longer accepted, because one short name can fit models in several projects. | Reconnect using the full `tenant__project__model` name, or `tenant__project__model__persona` for a persona view, exactly as it appears in the database dropdown (as listed), or use the model id. A catalogue is matched only by its full name or its model id, never by a short name or a model's display name. |
| "Catalog ... is ambiguous" | The full name fits more than one catalogue because a model name itself contains `__`: for example the `payments` view of model `sales` and a model named `sales__payments` in the same project both have the full name `acme__p1__sales__payments` | Ask your Modeller to give the model, persona or fact group a distinct name, then reconnect to the intended qualified catalogue. A model id connects to the whole model, without selecting a persona or fact group. The server refuses to guess, because guessing could return the wrong model's data. |
| "Model metadata is temporarily unavailable" | The server could not read the list of models for one or more projects, and the catalogue you named could belong to one of them: a full name that begins with an unread project's `tenant__project__` part, or a model id the projects that were read do not hold | Retry the request. If it persists, ask your System Administrator to check the model service. While a project cannot be read, a full name still connects only if that project could not hold it, that is, if the name does not begin with that project's `tenant__project__` part. A project name can itself contain `__`: while project `p1__sales` cannot be read, `acme__p1__sales__analyst` waits too, because it could be a catalogue of that project. |
| "Authentication failed" | Wrong credentials | Check your email and password or personal access token for the intended workspace. |
| Wizard steps and refreshes pause for 15-45 seconds, then "the query could not be executed" | Excel is connecting to a containerised gateway through `localhost` | Reconnect using the gateway machine name. For HTTPS, use the name on the certificate. |
| "No cubes found" | No published model | Ask Modeller to save and publish the model in Model Builder. |
| Excel cached a bad connection | Stale connection | Data → Queries & Connections → Delete connection → reconnect from scratch. |
| "Provider cannot be found. It may not be properly installed." | The MSOLAP OLE DB provider (see Prerequisites above) is missing or only partially registered | Reinstall the OLE DB Driver for Analysis Services as Administrator (use the installer's Repair option if it is already listed in Programs and Features), matching your Excel's bitness, then reboot if a restart is pending before retrying. |
| Refresh spins (hourglass) after reopening a saved workbook | Excel's native MSOLAP credential dialog opened minimised or behind the workbook, waiting for password/catalog input | Alt+Tab or minimise Excel to find Microsoft's connection dialog (not Tessallite). Re-enter credentials. Save password on first connect if offered. |

---

## Related

- [Connect Excel via XMLA](../getting-started/connect-excel.md)
- [Step-by-step Excel Scenarios](../analyst-guides/excel-scenarios-step-by-step.md)
- [JDBC Connection Guide](jdbc-connection-guide.md)
- [Power BI Connection Guide](powerbi-connection-guide.md)
- [Excel Connection Problems](../troubleshooting/excel-connection-problems.md)

---

← [LookML Emitter](lookml-emitter-guide.md) | [Home](../index.md) | [Excel Catalogues per Fact Group →](excel-fact-group-catalogues.md)
