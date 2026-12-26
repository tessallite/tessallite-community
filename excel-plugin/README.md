# Tessallite Excel Plugin

Office Add-in for Excel that integrates with the Tessallite semantic layer platform.

## Persona and result contracts

Model-service owns personas, security and semantic validation. The add-in sends
the selected model/persona identities and honors service denials. A context
switch distinguishes the pending selection, confirmed stored scope and worksheet
refresh submission. A failed switch displays stale or blocked status; native
OLAP connections retain their independent scope. Reauthentication also reconciles
the stored scope and resubmits recalculation, so existing authentication-error
cells can recover without re-entering formulas.

Chat reloads retain result completeness even with query traces hidden. Legacy
answers without trustworthy metadata remain unknown. Insert Table preserves
explicit and unknown historical bounds; only known system limits may expand.
Unsupported calculated-output, derived-grain, recipe or HAVING replay is blocked
instead of simplifying the query. Inserted partial results carry a worksheet
notice; post-insert metadata or footer failures produce a warning.

Source checks do not establish successful native Office storage or recalculation.

## Requirements

- Node.js 20.19+, 22.13+, or 24+ (matching the test DOM runtime)
- npm 9+
- Python 3 for reading local certificate settings from `tessallite/.env`
- Git Bash and OpenSSL for local certificate installation (already used by the local deployment; resolved from `TESSALLITE_GIT_BASH_BIN` / `TESSALLITE_OPENSSL_BIN` in `tessallite/.env`; otherwise Git Bash comes from the Git for Windows folder, and OpenSSL from `PATH` or that folder)

## Setup

```bash
npm install
```

`npm run certs:install` uses the shared local certificate generator and writes
the CA and HTTPS certificate into `tessallite/infra/certs`. It preserves a valid
matching pair and existing CA, and checks the certificate chain and requested
hostnames. Optional `CERTS_DIR`, `CERT_DOMAINS` (comma-separated names or IP
addresses), `CERT_DAYS` and `CERT_RENEW_WINDOW_DAYS` select the output
directory, names, lifetime and renewal window. The command does not replace the
gateway certificate files, and refuses to rotate the CA in frontend-only mode
when a gateway certificate exists so the stack never splits across two CAs
(use `bash deploy/local/generate-local-certs.sh` and `fast-deploy.sh` for
coordinated renewal, then republish `tessallite-local-ca.crt` and
`tessallite-local-ca.crl` to the client setup share).

Every server certificate names a revocation list (CRL) signed by the local CA,
`http://<machine>:3000/tessallite-local-ca.crl`, which the frontend serves over
plain HTTP. Windows clients that check revocation (Schannel after a Windows
update, WinHTTP, the Analysis Services client, Npgsql) refuse a certificate
without one. A certificate issued before this change is reissued from the same
CA on the next run, so client PCs keep their trust. `CERT_CRL_URL`, or
`CERT_CRL_HOST` and `CERT_CRL_PORT`, change the address; it must be plain
`http://` and reachable from the client PCs (Bug-12149).

The Vite development and preview servers read this same pair, but only when it
matches its key, covers the requested names and chains to the
`tessallite-local-ca.crt` beside it. An existing valid `~/.office-addin-dev-certs`
pair remains a fallback until the shared pair is valid. A relative `CERTS_DIR` in
`tessallite/.env` is resolved against `tessallite/` for both the installer and Vite.
The installer also refuses, without touching gateway files, when the existing
gateway certificate does not chain to the local CA.
Trust `tessallite-local-ca.crt` on every client machine. The generator installs it
in the Windows current-user store and prints the platform trust instructions;
the PC setup below installs the CA into machine Root. Production uses a publicly trusted HTTPS
certificate. A Microsoft-labelled certificate issuer is not required for local
development; see [Microsoft's manifest requirements](https://learn.microsoft.com/en-us/office/dev/add-ins/develop/add-in-manifests).

## Development

```bash
npm run dev        # Start Vite dev server on port 3001
npm run build      # TypeScript check + production build
npm run preview    # Preview production build on HTTPS port 3443
npm test           # Type-check the add-in and unit tests, then run the offline tests
npm run test:typecheck # Check the add-in and unit tests without running them
npm run test:watch # Run tests in watch mode
```

The add-in reads the product release version from the repository's root
`VERSION`. Release builders inject the same value as `VITE_TESSALLITE_VERSION`
in both frontend build stages; the image builds stop with a clear error when it
is missing, because root `VERSION` is outside their build context.
`scripts/generate-manifest.sh` maps that value to the Office manifest version:
the numeric core plus a fourth part that rises from internal builds (`0`)
through candidates (`-rc.N` gives `N`) to the stable release (`9999`), so Office
accepts every upgrade. Internal builds (`-dev.<sha>`) of one core all map to the
same version (`.0`): Excel loads their pane and functions from the server, but
to pick up a manifest change between two internal builds, remove the add-in in
Excel and add it again. `PLUGIN_OUTPUT_DIR` selects the generated manifest and
function-metadata directory when packaging. The generator needs only a POSIX
shell and Node.

### Live harnesses (need a running Tessallite server)

```bash
npm run harness:functions        # the BUILT functions bundle, headless in Node, against a real server
npm run harness:pane             # real pane code over a recording Office.js shim (jsdom)
npm run harness:pane:playwright  # the real pane in headless Chromium, driven by its accessible names
npm run harness:typecheck        # type-check the harness sources
```

### The test-profile build (no login)

```bash
npm run build:test-profile   # VITE_TESSALLITE_TEST_PROFILE=1: a bundle that signs ITSELF in
```

A copy of the add-in with the login removed, used only as a build step for the
headless functions harness and the Playwright pane harness above -- it is never
sideloaded into native Excel. It bakes a preset profile (server URL, tenant,
credentials, project, model) from the same `TESS_HARNESS_*` environment the
harnesses use, and stamps a visible `TEST BUILD` marker in the pane header and
in the bundle. Both entries write to `dist-test-profile/`. Keep that directory
private and delete it after testing. Never copy its contents into `dist/`.

It CANNOT be produced from a release target: `scripts/testProfileGuard.mjs`
refuses the build when the flag meets a release marker or a non-local
`PLUGIN_BASE_URL`, fails closed on a base URL it cannot parse, and is called by
`vite.config.ts` and CI alike. An ordinary `npm run build` contains no marker
and no credentials.

The native-Excel harness (`tessallite/tests/excel-xmla`) runs in attach mode
against the PRODUCTION add-in instead; see that harness's README.

These are deliberately excluded from `npm test`, which must stay offline and
deterministic. They exist because the unit suite mocks the network and therefore
cannot see a defect that lives in the SHAPE of the real server response — which
is what Bug-9876 was. Setup, environment variables and the full check list are in
`tests-harness/README.md`; the design and the capability inventory are in
`docs/architecture/architecture_excel-plugin-test-harness.md`.

### Sideloading in Excel

The local shared-folder catalogue should point at a folder that contains a valid `manifest.xml`, for example:

```text
\\SERVER\Share\TessalliteExcelAddin
```

That folder contains a local `manifest.xml` for the task pane. It points Excel at:

```text
https://localhost:3443/excel-plugin/index.html
```

1. Start or confirm the local HTTPS add-in host on port `3443`.
2. In Excel, open **File > Options > Trust Center > Trust Center Settings > Trusted Add-in Catalogs**.
3. Paste the shared-folder catalogue path into **Catalog URL** and click **Add catalog**.
4. Tick **Show in Menu** for the catalogue, click **OK**, then restart Excel.
5. Open the blue **Add-ins** ribbon button, usually shown with the tooltip **Insert Add-ins**.
6. Open the **Shared Folder** tab and click **Refresh**.
7. Select the Tessallite tile, add it, then open the Tessallite ribbon button from **Home**, **Insert**, or **Developer**.

### Client PC setup from the add-in share (Bug-10633)

The add-in works with Excel for Windows from Microsoft 365, with a one-time purchase of Excel 2019 (such as Home and Student) or 2021, version 2002 or later, and with volume-licensed Excel 2021 or later. A volume-licensed Excel 2019 and Excel on iPad cannot load it.

For a publicly trusted server, omit both local certificate files from the share.
Setup checks the add-in and gateway over HTTPS before registering the catalogue.

When the server uses the local development certificate authority, each Windows
PC must trust that authority in its **machine** store before Excel can load the
add-in and its formulas. `pc-setup/` holds the one-time setup script for that.
Copy both files into the share, next to `addin\manifest.xml`,
`certs\tessallite-local-ca.crt` and `certs\tessallite-local-ca.crl` (the
server's `tessallite/infra/certs/tessallite-local-ca.crt` and `.crl`):

```text
\\SERVER\Share\TessalliteExcelAddin\1-setup-this-pc.cmd
\\SERVER\Share\TessalliteExcelAddin\setup-this-pc.ps1
\\SERVER\Share\TessalliteExcelAddin\pc-setup.json
```

Copy `pc-setup/pc-setup.example.json` to `pc-setup.json` in that share and set
`GATEWAY_XMLA_PUBLIC_URL` to the public gateway URL configured in the server's
`tessallite/.env`. Copy only that public URL, never the environment file or
credentials. The script checks `/health` on this configured HTTPS origin,
including its port; it does not assume the gateway shares the add-in hostname
or uses port 8080. Missing or invalid configuration fails before certificate
installation. The packaged Live Connection wizard uses that same gateway base
URL at build time, falling back to `VITE_GATEWAY_URL` when it is unset.

The user closes Excel and double-clicks `1-setup-this-pc.cmd` (not "Run as
administrator"). The script reads the server address from the shared manifest,
checks that the name resolves, adds any supplied authority to the machine Root store and
its revocation list to the machine CA store (accept the administrator prompts), checks
the add-in host and gateway over HTTPS with Windows revocation checking on
(`curl.exe`), and registers the share as a trusted catalogue. Each step prints
`ok` only after it has been verified: the authority is looked up by thumbprint
and the revocation list by its hash, never by name, and the script ends with
`SETUP NOT COMPLETE` and a non-zero exit code when any step failed. The stored
revocation list keeps the check passing when the server's HTTP port is not
reachable from the PC.

Excel keeps one network share in its add-ins menu (`Flags` = 1 under
`HKCU\Software\Microsoft\Office\16.0\WEF\TrustedCatalogs`). With two marked
shares Excel deletes the whole list at its next start and shows no message.
Microsoft does not document this; it was measured with Excel 16.0.20625. The
script therefore never marks a second share: it leaves the existing one as it
is, stops, and tells the user to have the manifest copied into that share or to
clear **Show in Menu** for it. Clearing it also takes the add-ins already
added from that share off the ribbon; after ticking it again the user has to add
them again.

### Formulas and the pane share one page

The pane and the `TESSALLITE.*` formulas run on one page, and Excel opens one
copy of it for each open workbook. Each workbook's formulas use the connection,
model and persona of that workbook. See
`docs/architecture/architecture_excel-custom-functions-runtime.md`.

After a manifest change, remove the add-in and insert it again on each PC.

Troubleshooting:

- `#NAME?` for all functions: the functions did not register
  this session. Re-insert the add-in via **Insert > My Add-ins > Shared
  Folder**; a plain Excel restart does not always start it.
- Opening the pane or signing in alone is not evidence that custom functions
  are unbound. The pane starts its bounded recovery check only after it writes
  a `TESSALLITE.*` formula; native CUBE formulas do not start that check. If
  the attempted custom function receives no current acknowledgement, reinsert
  the add-in or restart Excel as above.
- Add-in part-loads (functions work but no ribbon icon, or vice versa) after
  repeated add/remove cycles: close Excel, delete the contents of
  `%LOCALAPPDATA%\Microsoft\Office\16.0\Wef`, reopen, re-insert. This also
  clears `OfficeRuntime.storage`, so sign in again through the pane.
- `=TESSALLITE.DIAG()` reports the state (storage API, context
  read, model context, server URL, and connectivity) directly in a cell for
  support diagnosis. The diagnostic uses the same context read as formulas.
- A formula burst shares one context read. If the workbook's session is not
  restored within 25 seconds, cells return an explicit error instead of
  remaining at `#GETTING_DATA`.

The manifest must keep `VersionOverridesV1_0` with the custom functions
Script URL pointing at the classic-script `functions.iife.js` bundle:
perpetual Office ignores a V1_1 CustomFunctions extension point for
sideloaded add-ins, and an ES module crashes the JS-only runtime.
`manifestCustomFunctions.test.ts` pins this structure.
That guard recursively scans every Vitest/Vite JavaScript and TypeScript source
extension, including `.js`, `.jsx`, `.mts`, and `.cts`, when checking raw imports.

## Architecture

The task pane has three tabs: **Analyse** (Report Builder), **KPIs**, and **Ask** (conversational agent).

The compact pane keeps its header, tabs and connection/persona footer visible. Click the project/model title to select the project, model or persona. The brand mark opens plugin information; the gear menu contains profile switching, Diagnostics and sign-out. Analyse uses compact zone rows and an icon toolbar; hover or focus an icon for its action label. Search, Certified and sorting controls sit above the field sections. KPI status pills filter the list. In Ask, the conversation selector and composer stay fixed while the message log scrolls.

Warnings and errors use one bounded notification region in the pane's normal
layout, so messages do not cover report controls. A connection outage is shown
once in the persistent retry banner; recovery removes that banner.

The default Excel insert paths are connectionless:

- Ask uses the same chart artifact for the pane and the worksheet. The agent supplies the chart type, column roles and shaped rows.
- Insert Chart maps that type to an Excel chart, uses the first column for categories and pivots long series or plots the remaining numeric columns of a wide result. A turn without a supported chart has no chart insert.
- Single-value measure and KPI inserts use `TESSALLITE.VALUE`, `TESSALLITE.KPI`, and `TESSALLITE.MEMBERVALUE` custom functions that run through the add-in session.
- Local PivotTable inserts query Tessallite through the plugin API, write a flat grouped result to a hidden backing worksheet, create a namespaced `_tsl_data_*` Excel Table, and build a native range-backed PivotTable over it using the Report Builder Rows, Columns, Filters, and Values zones.
- Local PivotTable inserts fail closed when Excel cannot resolve any requested row, column, value, or filter field. The add-in aborts the insert, names the unresolved fields by zone, and removes the created backing sheet/table instead of reporting success for an incomplete layout.
- Local PivotTable inserts are limited to additive standard measures. Calculated, variant, semi-additive, and non-additive measures should be inserted as a table or connection-backed CUBE formula so Excel does not freely re-aggregate them.
- Advanced CUBE formulas use the workbook Analysis Services connection named `Tessallite` that you configure and confirm in the workbook connection wizard.

`TESSALLITE.*` formulas fail closed when their model argument does not match the active model stored by the task pane, preventing a workbook from recalculating against the wrong model after a model switch.

- `src/App.tsx` — Root application shell (3-tab switcher, header, footer)
- `src/api/` — API clients (auth, agent service, model service, query router)
- `src/components/ReportBuilder/` — Report Builder panel (measures, dimensions, query execution)
- `src/components/KpiPanel/` — KPI scorecard panel (batch evaluation, insert table/chart)
- `src/components/AskTessallite/` — Chat panel, message bubbles, insert actions
- `src/components/LoginScreen/` — Login form
- `src/components/Toast/` — Toast notification system
- `src/hooks/` — React hooks (useAuth, useExcel, useModel)
- `src/utils/` — Storage abstraction, Excel formulas, Office.js spike, metadata persistence
- `src/types/` — TypeScript type definitions

## Refresh and Cache Invalidation

The Report Builder toolbar's Refresh menu provides two refresh actions:

- **Refresh** — clears the custom function caches (KPI eval, KPI list,
  named-set preview) and triggers a workbook full recalculation. This ensures
  `TESSALLITE.VALUE`, `TESSALLITE.KPI`, and `TESSALLITE.MEMBERVALUE` formulas
  fetch fresh values immediately instead of serving up-to-60 s stale data from
  the TTL caches. Profile switch, persona switch, and logout also trigger this
  invalidation automatically (Bug-6912).
- **Refresh sheet data** — re-executes every Tessallite-inserted table on the
  active sheet using its stored semantic query, under the current session and
  persona. Tables whose stored project/model do not match the active session
  are skipped (fail-closed: never silently re-pointed at another model).
  Tables whose returned column set differs from the original insert are also
  skipped (schema drift protection). After rewriting, any local PivotTables
  backed by those tables are refreshed. Every skip or warning carries a
  per-table reason, surfaced in the UI behind **Show details** under the
  buttons.

## Cell-write concurrency (Bug-7397)

Two Tessallite operations must never mutate the same worksheet cells at the
same time -- that is how a table ends up showing one query's numbers under
another query's provenance. Exclusion is spatial and holds by construction:

- The sheet grid is partitioned into fixed 64x64 cell **blocks**
  (`workbookMetadata.cellBlockKeys`). A lock key names one block, so two
  operations whose rectangles overlap NECESSARILY share a key. There is no
  signal to publish and re-read, and therefore no sampling-instant race.
- **Every** first-party cell write participates. The table insert and the table
  refresh acquire the blocks covering the cells they touch; every other writer
  (formula, literal, named set, the KPI writers, the scorecard) goes through
  `utils/lockedCellWrite.withPinnedCellWrite`, which resolves the target from
  ONE host sample, derives the blocks from the rectangle it is about to write,
  and runs the write against those pinned coordinates. A writer that opened its
  own `Excel.run` would be outside the contract, which is exactly the gap this
  helper exists to close -- add new cell writers through it.
  Chart and local-pivot inserts are the deliberate exception: they write into a
  worksheet they create in the same operation, which nothing else can be
  touching.
- A refresh's footprint includes the table's **provenance footer row** at both
  its current and post-resize position, so growing or shrinking a table moves
  the footer atomically instead of eating or orphaning it.
- A refresh that must GROW probes the rows it would newly claim first. If they
  hold anything other than our own footer, the table is left completely
  untouched and skipped with a reason (Bug-8340) -- a refresh never destroys
  user content to make room for itself.
- Participation is machine-checked, not merely documented.
  `src/__tests__/cellWriteContract.test.ts` builds a real TypeScript Program and
  works on the TYPED AST. An Office mutation is an assignment to
  `.values`/`.formulas`/`.hyperlink`/... (property OR static bracket access, any
  assignment operator), a call to a range-mutating method, or a `Reflect.set` /
  `Object.defineProperty` / `Object.assign` onto a range -- identified by the
  RECEIVER'S TYPE, unwrapping casts so `(range as unknown as X)` cannot erase
  it, while a `Set.add` or `Map.clear` is excluded by type. On a cell-owning
  type (`Range`/`Table`/`Worksheet`/row+column collections) the default is
  fail-closed: a method in neither the mutating nor the read-only set is
  reported, so an office-js upgrade adding a new mutating API fails the test
  instead of shipping silently.
  Lock scope is the BODY of the callback passed to
  `withPinnedCellWrite`/`withTableLocksKeys`, with the helper resolved by SYMBOL
  (a local shadow does not open a span) and a closure that escapes the callback
  not counted as locked. Anything outside every lock body must be on an
  allowlist keyed by file + ENCLOSING FUNCTION + statement, with occurrences
  counted, so one site's justification cannot cover another. `Excel.run` is
  restricted to an approved module list through any spelling of the namespace
  (`const host = Excel`, `globalThis.Excel`, `(Excel as any)`), and the scanned
  file-set is asserted TOTAL against an independent sweep so no directory or
  file extension can quietly fall outside it.
  What it CANNOT do is prove a lock is HELD at runtime -- that is what the
  per-writer deferral tests in `lockedCellWrite.test.tsx` do. The detector is
  pinned by negative fixtures reproducing every write shape that escaped a
  previous review round (five rounds' worth), with the type-sensitive ones run
  against a REAL typed program rather than the no-lib fixture harness.
- Waiting for a block is bounded (`DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS`). The
  deadline bounds only the WAIT, never the critical section: interrupting a
  holder would admit a second writer into cells the first may still be
  mutating. On expiry the waiter abandons its work entirely and the user is told
  the cells are busy -- an insert reports `blocked`, a refresh reports an honest
  skip with a retry hint.

Every Refresh, switch and sign-out starts a new cache generation, so a formula
that started earlier cannot return an old value.

## Insert Mode

A global insert-mode setting (persisted in `OfficeRuntime.storage`) controls
how Report Builder inserts single values and KPI scorecards.

- **Live** inserts formulas that refresh on recalculation. This is the default.
  A scorecard uses one KPI formula per property without a separate evaluation first.
- **Static** writes the current values once. An empty measure leaves the cell
  unchanged and displays a message. A scorecard evaluates all selected KPIs
  in one batch and stops before writing if any evaluation fails.

The **Live** checkbox is in the Report Builder toolbar. Explicit CUBE formula
actions always insert formulas.

## Answer pop-out

Any answer with rows shows a **Pop out** action, which opens it in an Office
dialog window sized to the screen. The shared chat UI's own maximise control can
only ever fill the task pane — Office exposes no API to widen a task pane — so
the dialog is the only way to get a result big enough to present from. In the
task pane the Visual panel's maximise is routed to the same window; the web app
keeps the in-pane overlay, where a browser window is available to grow into.

The payload carries `kind: "chart" | "table"`: a turn that renders a chart pops
out as a chart, anything else as its table. `buildPopoutPayload()` in
`utils/chartPopout.ts` assembles it, so both entry points always agree.

A dialog cannot read add-in storage or call the API; Office allows it only
`messageParent`/`addHandlerAsync`. So `chart-dialog.html` announces itself once it
is listening and the task pane posts the payload back over that channel. Nothing
is persisted and no data goes in the URL.

This needs DialogApi 1.2 (for `messageChild`), which is not declared in the
manifest on purpose — a manifest requirement would stop the whole add-in loading
on a host that lacks it. `isChartPopoutSupported()` feature-detects instead, and
the action is hidden when the host cannot deliver the payload.

### Save, Copy and Close

The pop-out window carries a thin toolbar. **Save** is a menu whose contents
follow the kind — table: Excel, CSV, TSV; chart: SVG, PNG — and every table
export carries its column headers. **Copy** writes a table to the clipboard as
both `text/html` (a `<table>`, so Excel pastes a grid with headers) and
`text/plain` TSV, and a chart as `image/png`. **Close** asks the task pane to
close the dialog, which is how Office closes one.

These live in the pop-out and not in the pane because the pop-out is a real
browser window: `<a download>` and image clipboard writes are unreliable inside
the task-pane iframe. Every clipboard and download call reports its outcome in
the window, so a refusal is visible rather than a click that did nothing.

**Save as Excel adds no dependency.** `utils/xlsxWriter.ts` builds a
single-sheet .xlsx in the browser — a STORE-only ZIP (hand-computed CRC-32, no
DEFLATE) of the five required OOXML parts, with text cells as inline strings so
there is no shared-strings part and numbers written bare so Excel stores them as
numbers. The dialog posts the base64 to the task pane, which calls
`Excel.createWorkbook` (ExcelApi 1.8): the result opens as a new workbook in the
user's own Excel with no download and no file dialog, and they keep it with
Excel's own Save. Hosts below ExcelApi 1.8, and results past a conservative
message size, download the same bytes instead. The pane posts the outcome back
so a failed open is visible in the window.

**PNG is rasterised, not exported.** Charts use the ECharts SVG renderer, whose
toolbox cannot emit PNG. `utils/popoutExport.ts` serialises the live `<svg>`,
loads it as an image and draws it onto a canvas at `devicePixelRatio`; the same
blob serves Copy and Save as PNG.

## Storage

A remembered profile fills in the server, tenant and email. For single sign-on,
enter a personal access token from the web app in the password field. The
add-in stores neither passwords nor personal access tokens. The
session JWT is kept in `OfficeRuntime.storage`, so a workbook opened again
resumes its own connection. Check the server address before switching or removing a profile. If sign-out is incomplete, select Retry and wait for the workbook to refresh before using its results.

With the pane open, a pane interaction or worksheet selection in the previous
15 minutes allows automatic renewal before expiry. The model service checks
the account, tenant and any personal access token again. A directory (LDAP)
password sign-in requires a readable Active Directory `userAccountControl`
showing an enabled user and unchanged groups and attributes for renewal.
Missing status, a change in access or an unreachable directory ends
the session and the user signs in again. The original sign-in deadline stays
fixed (`EXCEL_SESSION_HOURS`, default and maximum 8).

## Non-Excel BI Clients

Looker Studio/Data Studio direct does not run through the Office.js add-in or
Excel/XMLA surface. It uses the Tessallite PostgreSQL wire gateway without
LookML. A customer-supplied Looker instance can optionally consume a generated
LookML adapter. See
`../../docs/architecture/architecture_looker-studio-and-lookml-compatibility.md` and the
integration help pages under `../help/integrations/`.

## Design Tokens

Tokens in `src/theme.ts` mirror the main Tessallite frontend (`frontend/src/theme/tokens.ts`). Keep them in sync.

## Testing

Three tiers, with one home per behaviour:

- `npm test` — the offline unit suite. Mocks the network, so it cannot see a
  defect that lives in the SHAPE of a real server response.
- the harnesses above — real client, real server, nothing mocked between the
  add-in's own code and the network. They assert the JS TYPE of every value that
  reaches a cell.
- native Excel on a Windows host — the only place real recalculation, real
  dynamic-array spill and real PivotTable aggregation can be observed. Designed,
  not built; see the architecture document.

CI runs the unit suite, the type checks and the build on every push, and the
harnesses whenever a Tessallite server is configured through the
`TESS_HARNESS_*` secrets.
