import { interpolate, localizeObject } from "./runtime";

/**
 * Central English fallback string table for the Excel add-in (F-025-26 / Bug-5565).
 *
 * Runtime localization is provided by `runtime.ts`: Office/browser locale
 * selects the active language, German and French currently have a localized
 * task-pane subset, and every missing key falls back to this English table.
 * Keys mirror the platform's `en.json` grouping convention (domain.key).
 */
const englishStrings = {
  errors: {
    badRequest: "Invalid request. Check the selected fields and filters.",
    timeout: "Request timed out. Narrow the filters and try again.",
    session: "Session expired. Please sign in again.",
    denied: "Permission denied. Check your persona or ask an administrator for access.",
    missing: "Resource not found. Check the model and its published fields.",
    deploy: "The published version of this model is unavailable. Ask a modeller to deploy the model again, then refresh.",
    large: "Request too large. Select fewer fields or narrow the filters.",
    invalid: "Invalid query. Check the fields, filter values and operators.",
    limit: "Too many requests. Wait a moment and try again.",
    source: "The source could not process the query. Check the fields and filters.",
    busy: "Service temporarily unavailable. Try again later.",
    server: "A server error occurred. Try again later or contact support.",
    failed: "Request failed. Check your selection and try again.",
    rebuild: "The saved query no longer matches the model. Check the published fields and rebuild the table.",
    rowSecurity: "Row security blocked this query. Ask a modeller to check the access rules.",
    timeComparison: "A time comparison has no single set of detail rows. Drill from the base measure.",
    repeatedRows: "This drill would repeat rows. Ask a modeller to check the selected dimensions.",
    drillDefinition: "These detail columns cannot be combined. Ask a modeller to check the drill columns and joins.",
    noColumns: "Your access does not include any detail columns. Ask an administrator for access.",
    hierarchy: "This hierarchy cannot be expanded from this cell. Select another path or show detail rows.",
    stale: "The result changed. Restart the drill to load more rows.",
    combination: "These fields cannot be combined. Select another set of fields.",
    filterMembers: "A filter selects {{selected}} members. The limit is {{limit}}. Filter on a higher level, use a condition, or remove the filter to see everything.",
  },
  // ── Status ──────────────────────────────────────────────────────────
  status: {
    connected: "Connected",
    disconnected: "Disconnected",
    reconnecting: "Reconnecting",
    loading: "Loading...",
  },

  // ── App shell ───────────────────────────────────────────────────────
  app: {
    title: "Tessallite",
    subtitle: "Excel plugin",
    askTessallite: "Ask Tessallite",
    ask: "Ask",
    scopeSelectorAria: "Select project, model and persona",
    signedIn: "Signed in",
    selectedValue: "Selected value",
    drillThrough: "Drill through",
    drillThroughCell: "Drill through selected cell",
    sectionsAria: "Tessallite task pane sections",
    projectSelectorAria: "Project selector",
    glossary: "Glossary",
    glossaryAria: "Open glossary",
    settings: "Settings",
    settingsAria: "Open settings",
    diagnosticsMenuItem: "Diagnostics",
    signOut: "Sign Out",
    projectLabel: "Project",
    tabAnalyse: "Analyse",
    tabKpis: "KPIs",
    retry: "Retry",
    viewingAs: "Viewing as",
    resetToDefault: "Reset to default",
    chatMessagesAria: "Chat messages",
    reportBuilderAria: "Report Builder",
    kpiScorecardAria: "KPI Scorecard",
    profileRemoved: "Profile removed",
    // Shown only by a VITE_TESSALLITE_TEST_PROFILE=1 build, so a test bundle
    // can never be mistaken for a shipping one.
    testBuildMarker: "TEST BUILD",
    testBuildSignInFailed: "TEST BUILD - preset sign-in failed",
  },

  // ── Projects ────────────────────────────────────────────────────────
  projects: {
    none: "No projects available. Create one in the Tessallite web app.",
    noModels: "No models available for the selected project.",
    loadFailed: "Failed to load projects",
    noneSelected: "No project selected. Add a project in the Tessallite web app.",
  },

  // ── Auth ────────────────────────────────────────────────────────────
  auth: {
    signingOut: "Ending the session and refreshing this workbook…",
    cleanupFailed: "Sign-out is incomplete. This workbook may still show previous results. Retry to finish signing out.",
    loginFailed: "Login failed",
  },

  // ── Login Screen ────────────────────────────────────────────────────
  login: {
    formAria: "Connect to Tessallite",
    brandName: "Tessallite",
    tagline: "Governed analytics",
    serverUrl: "Server URL",
    serverUrlPlaceholder: "https://your-tessallite.io",
    tenant: "Tenant",
    tenantPlaceholder: "Tenant slug",
    email: "Email",
    emailPlaceholder: "Email address",
    password: "Password",
    passwordPlaceholder: "Password",
    ssoHint: "Use single sign-on (SSO)? Create a personal access token in Tessallite on the web and enter it here instead of a password.",
    showPassword: "Show password",
    hidePassword: "Hide password",
    rememberProfile: "Remember this profile",
    connect: "Connect",
    serverUrlMustStart: "Must start with https:// or http://",
    serverUrlInvalid: "Invalid URL format",
  },

  // ── Connection ──────────────────────────────────────────────────────
  connection: {
    restored: "Connection restored",
    // Bug-7390: the old "Retrying..." wording did not say the health check
    // keeps running in the background (App.tsx polls every 30s) — a user who
    // saw this banner and left the pane had no way to know whether the plugin
    // was still trying or had given up silently.
    lost: "Connection lost. Checking again every 30 seconds.",
    // Bug-10155: shown when a TESSALLITE formula the pane just wrote produced
    // no acknowledgement from the formulas — the state that
    // leaves every cell as #NAME? after the add-in origin restarts. The
    // recovery path is the sideloading one recorded in
    // docs/architecture/architecture_excel-custom-functions-runtime.md; Office
    // registers the formulas when the add-in is re-inserted.
    functionsUnbound: "Excel could not load TESSALLITE.* formulas (#NAME?). For native CUBE formulas, check the workbook connection instead. Check that Excel can reach the Tessallite server. Re-insert the add-in from Insert > My Add-ins > Shared Folder, or restart Excel.",
    personaSwitchFailed: "The persona transition did not finish. The selection reflects stored scope; worksheet values may be stale.",
    contextPending: "Applying context. Existing worksheet values have not yet been refreshed. Native OLAP connections keep their own scope.",
    contextBlocked: "Stored context could not be confirmed. Data actions are unavailable and worksheet values must not be relied on.",
    valuesStale: "Stored context is shown, but worksheet values were not refreshed. Select Retry before using them. Native OLAP connections keep their own scope.",
  },

  // ── Toasts ──────────────────────────────────────────────────────────
  toasts: {
    sheetProtected: "This sheet is protected. Unprotect it or select another sheet before inserting.",
    insertReplayUnsupported: 'Cannot insert this saved answer: its calculated columns, grouping or filters cannot be reproduced faithfully. Request a new extraction; the preview has not been inserted.',
    excelBusy: "An Excel operation is already in progress",
    chartFromAgent: "Chart auto-created from agent suggestion",
    insertTableFailed: "Insert table failed",
    feedbackFailed: "Feedback submission failed",
    feedbackRecorded: "Feedback recorded",
    noDataToInsert: "No data to insert",
    resultCompletenessRequired: "Cannot create this worksheet visual because result completeness is not verified. Insert it as a table to retain a visible completeness status.",
    chartFormatsUnavailable: "Cannot insert this chart because the extracted values' formats or currency could not be verified. Run the question again or insert the result as a table.",
    pivotRolesRequired: "Cannot create a PivotTable because some column roles are unknown. Insert the result as a table.",
    chartColumnRolesRequired: "Cannot create the chart because the result does not identify which columns are categories and which are measures. Insert the result as a table.",
    noDataToChart: "No data to chart",
    chartCreated: "Chart created",
    // Bug-6733: the chart was created but a non-critical post-step (axis
    // formatting or metadata tagging) failed. The chart is visible and
    // correct; axis titles may default instead of showing the field names.
    chartCreatedWithPostStepWarning: "Chart created, but axis formatting could not be applied. The chart is visible; axis titles may show defaults.",
    // Bug-7397 R8-3: shown when an insert was blocked (another operation is in
    // progress on the target area, or the target could not be resolved) and
    // nothing was written -- so the user knows to retry rather than seeing a
    // silent no-op.
    insertTableBusy: "Could not insert the table right now — another operation is in progress on that area. Please try again in a moment.",
    chartInsertFailed: "Chart insertion failed. This may not be supported on your Excel version.",
    chartCreationFailed: "Chart creation failed",
    noDataForPivot: "No data for PivotTable",
    pivotInsertFailed: "Local PivotTable insertion failed.",
    // Bug-6909: classified error messages for PivotTable insertion failures.
    pivotInsertFailedCompat: "PivotTable creation is not supported in this version of Excel. This feature requires Excel 2019 or later, or Excel for the Web.",
    pivotInsertFailedMapping: "PivotTable creation failed: the field mapping could not be applied. Check that the selected measures and dimensions are compatible.",
    pivotInsertFailedGeneric: "PivotTable creation failed due to an unexpected error. Check the Diagnostics panel for details.",
    pivotCreated: "Local PivotTable created",
    // Bug-10593: the measure list needed for the additivity check failed to load.
    localPivotCatalogueUnavailable: "Could not load the measure list needed to check this Local PivotTable, so it was not inserted. Try again in a moment.",
    selectCellForDrill: "Select a cell in an inserted table or CUBE formula to drill through.",
    cellContextFailed: "Could not read cell context. Try selecting a cell first.",
    cubeDrillContextUnavailable: "Drill-through is unavailable because this CUBEVALUE contains slicer context that cannot be recovered.",
    drillMeasureUnavailable: "Drill-through is unavailable because this cell does not contain a resolvable measure id.",
    drillCrossTabUnavailable: "Drill-through is unavailable on a cross-tab table: its headers combine a column field with a measure, so a cell cannot be traced back to a single measure. Insert the same report without a field on Columns to drill through it.",
    // Bug-10306: a transient failure to read the table's details from Excel.
    drillCoordinateUnavailable: "This row has a dimension value Excel could not identify. Reinsert the table and select a measure cell to drill through.",
    drillMetadataUnavailable: "Could not read this table's details from Excel just now. Try drill-through again in a moment.",
    drillPopulationUnavailable: "This table’s original access, filters or row grouping cannot be verified. Refresh the table, or run the report again with simple dimension filters and insert a new table, before drilling.",
    drillDeploymentUnknown: "This table has no verified model deployment. Run the query again and insert a new table before drilling.",
    drillLegacyRecordUnproven: "This table was recorded by an earlier version of the add-in, and its record no longer matches the table's columns. Insert the report again to drill through it.",
    insertDrillRowsFailed: "Insert drill-through rows failed",
    noProjectForChat: "No project or model available. Please configure a project first.",
    sendMessageFailed: "Failed to send message",
    loadConversationFailed: "Could not load conversation",
    deleteConversationFailed: "Could not delete conversation",
    kpiChartNotSuitable: "KPI results are best viewed as values, not charts.",
    insertFailed: "Insert failed",
    queryNoResults: "Query returned no results",
    queryRowSecurityDenied: "Your row-level security permissions do not grant you access to any rows for this query. Nothing was inserted. This is a permissions restriction, not an empty result — do not read it as zero. Contact your administrator if you believe you should have access.",
    queryExecutionFailed: "Query execution failed",
    formulaInserted: "Formula inserted",
    valueInserted: "Value inserted",
    noMeasureValue: "This measure has no value. The cell was left unchanged.",
    incompleteTable: "Incomplete insert. Discard these rows and insert the table again.",
    refreshingValues: "Refreshing all function values...",
    // BA-08: success means Excel accepted the recalculation request; each
    // cell's new value arrives when its function call completes.
    refreshValuesRequested: "Recalculation of Tessallite function values was requested. Cells update as each value is returned.",
    refreshValuesFailed: "Function values could not be refreshed: Excel did not accept the recalculation request. Existing values were not updated.",
    // BA-02: two source rows claim the same cross-tab cell.
    crossTabDuplicateCoordinate: "This cross-tab cannot be built: the result contains more than one row for the same row and column members. Move a dimension from Columns to Rows, or insert the report without a Columns axis.",
    // BA-03: a measure filter is evaluated per group; extra slicer fields would change the groups.
    localPivotMeasureFilterGrain: "A local PivotTable cannot combine a measure filter with dimension filters: the dimension fields would change the groups the measure filter is evaluated on. Insert the report as a table, or move the dimension filters to Rows or Columns.",
    formulaInsertionFailed: "Formula insertion failed",
    cubeDrillConnectionNotTessallite: "Drill-through is unavailable for this CUBE formula: it does not name the \"Tessallite\" connection as its first argument, so its value may come from another model. Drill through a formula whose first argument is \"Tessallite\".",
    cubeDrillConnectionNotRecorded: "Drill-through is unavailable for this CUBE formula: the workbook does not record which model, persona and fact group its \"Tessallite\" connection serves. Confirm the connection setup in the connection wizard, then drill through again.",
    nativeConnectionNotRecorded: "No CUBE formula was inserted. Set up this workbook's \"Tessallite\" connection for the current model, persona and fact group in the connection wizard, then confirm the setup there and insert again. Formulas that need no connection (TESSALLITE functions) work without this.",
    kpiInsertionFailed: "KPI insertion failed",
    noKpisAvailable: "No KPIs available",
    scorecardInsertionFailed: "Scorecard insertion failed",
    kpiUndeployedFormula: "This KPI is not yet deployed. CUBE formulas for undeployed KPIs will show #N/A until the KPI is deployed from the model builder.",
    couldNotLoadMembers: "Could not load members",
    namedSetAdvancedExpression: "This list needs a single dimension for zone placement.",
    namedSetNoMembers: "This named set has no resolvable members to filter by.",
    namedSetResolveFailed: "Could not resolve this named set. Try again.",
    hierarchyResolveFailed: "Could not resolve this hierarchy level to a field.",
    hierarchyDetailFailed: "Could not load hierarchy detail. Try again.",
  },

  // ── KPI Panel ───────────────────────────────────────────────────────
  kpiPanel: {
    evalError: "KPI values could not be evaluated right now. The list below is current; try refreshing.",
    loadError: "Could not load KPIs. Check your connection.",
    // Bug-8710/Bug-8712 — the add-in shows PUBLISHED definitions only. When the
    // published version of the model cannot be read, nothing is shown at all
    // rather than the unpublished draft.
    deployedSnapshotInvalid: "The published version of this model is unavailable, so its KPIs cannot be shown. Ask a modeller to deploy the model again, then refresh.",
    tryAgain: "Try again",
    noKpisTitle: "No KPIs yet",
    noKpisDescription: "Create KPIs in the Tessallite web app, then come back here to view and insert them.",
    refreshKpis: "Refresh KPIs",
    insertAllScorecard: "Insert all KPIs as a scorecard table",
    good: "Good",
    warning: "Warning",
    poor: "Poor",
    filterAll: "All",
    filterCertified: "Certified",
    searchPlaceholder: "Search KPIs",
    statusFilterHint: "Click a status to filter",
    notEvaluated: "not evaluated",
    noSearchMatch: "No KPIs match your search",
    insertTableTitle: "Insert this KPI as a mini-table in the worksheet",
    insertTable: "Insert Table",
    insertChartTitle: "Insert this KPI as a chart comparing value vs target",
    insertChart: "Insert Chart",
    targetPrefix: "Target:",
    targetLabel: "Target",
    currentLabel: "Current",
    headers: {
      kpi: "KPI",
      value: "Value",
      goal: "Goal",
      status: "Status",
    },
    metric: "Metric",
  },

  // ── KPI Library (Report Builder) ────────────────────────────────────
  kpiLibrary: {
    insertScorecard: "Insert KPI Scorecard",
    noSearchMatch: "No KPIs match your search",
    noKpisAvailable: "No KPIs available",
  },

  // ── Field-library section names (Bug-6710 chevron aria labels) ──────
  library: {
    measuresSection: "measures",
    kpisSection: "KPIs",
    namedSetsSection: "named lists",
    dimensionsSection: "dimensions",
    hierarchiesSection: "hierarchies",
  },

  fieldCard: {
    previewMembers: "Preview members",
    previewMembersAria: "Preview members for {{name}}",
    addToRowsAria: "Add {{name}} to Rows",
    detailsAria: "{{action}} for {{name}}",
    addToRows: "Add to Rows",
    addToColumns: "Add to Columns",
    addToFilter: "Add to Filter",
  },

  // ── Measure Card (Bug-6713 + Bug-6705 i18n sweep) ────────────────────
  measureCard: {
    chipCalculated: "Calc",
    removeFromValues: "Remove from Values",
    insertAsFunction: "Insert as formula",
    insertAsCubeFormula: "Advanced: Insert as CUBEVALUE formula (requires workbook connection)",
    addToValues: "Add to Values",
    addToFilter: "Add to Filter",
    hideDetails: "Hide details",
    showDetails: "Show details",
    detailDescription: "Description",
    detailAggregation: "Aggregation",
    detailFormat: "Format",
    detailFolder: "Folder",
    detailSemiAdditive: "Semi-additive",
    detailDefinition: "Definition",
  },

  // ── Dimension Library (Bug-6713 + Bug-6718 i18n sweep) ───────────────
  dimensionLibrary: {
    closeMemberPreview: "Close",
    closeMemberPreviewAria: "Close member preview",
    noSearchMatch: "No dimensions match your search",
    noItemsAvailable: "No dimensions available",
    membersLabel: "Members",
    noMembersFound: "No members found",
  },

  // ── Measure Library (Bug-6718 i18n sweep) ────────────────────────────
  measureLibrary: {
    noSearchMatch: "No measures match your search",
    noItemsAvailable: "No measures available",
  },

  // ── Named Set Library (Bug-6718 i18n sweep) ──────────────────────────
  namedSetLibrary: {
    dimension: "Select the dimension for these keys",
    fixed: "Fixed",
    dynamic: "Dynamic",
    filtered: "Filtered",
    mdx: "MDX",
    list: "List",
    members: "Members from {{dim}} ({{count}})",
    top: "Top {{count}} {{entity}} by {{measure}}",
    bottom: "Bottom {{count}} {{entity}} by {{measure}}",
    conditions: "{{entity}} matching {{count}} conditions",
    loadingPreview: "Loading preview...",
    more: "...and {{count}} more",
    truncated: "Only part of the list was returned.",
    rows: "Insert as Rows",
    columns: "Insert as Columns",
    filter: "Insert as Filter",
    cubeSet: "Insert as CUBESET",
    noSearchMatch: "No named lists match your search",
    noItemsAvailable: "No named lists available",
    previewMissing: "List not found. Check your persona and ask a modeller to confirm the list is published.",
    previewAdvanced: "Preview is unavailable for advanced MDX. Use an XMLA connection.",
    previewIncomplete: "List membership could not be verified. Ask a modeller to check the list definition.",
    previewDenied: "Row security prevents access to all members. Ask an administrator to check your access.",
    previewEvaluationFailed: "The list could not be evaluated. Try again later, or insert it as CUBESET.",
    previewTruncated: "The complete list membership could not be retrieved, so the list was not placed. Narrow the list, or insert it as CUBESET.",
    previewZone: "This list cannot be placed in a zone because its members do not form a filter on one flat dimension. Insert it as CUBESET instead.",
    previewMember: "This list cannot be placed in a zone because it contains a member that a filter list cannot hold, such as a blank one. Insert it as CUBESET, or filter the blank member separately.",
    previewEmpty: "No preview data available.",
    previewFailed: "The list members could not be loaded. Check your connection and try again.",
  },

  // ── Confirm dialogs (Bug-6705 i18n sweep) ────────────────────────────
  confirm: {
    overwriteActiveCell: "The active cell range already contains data. Overwrite existing data?",
    overwriteTargetCell: "The target cell already contains data. Overwrite?",
  },

  // ── Hierarchy Card ───────────────────────────────────────────────────
  // Human labels for the backend hierarchy type enum (explicit /
  // date_embedded / segment). The chip previously rendered the raw enum
  // token ("date_embedded") -- the Bug-6716 defect class.
  hierarchyCard: {
    typeCalendar: "Calendar",
    typeExplicit: "Hierarchy",
    typeSegment: "Segment",
  },

  // ── KPI Card ────────────────────────────────────────────────────────
  kpiCard: {
    chipKpi: "KPI",
    chipCertified: "Certified",
    chipDeprecated: "Deprecated",
    hideDetails: "Hide details",
    showDetails: "Show details",
    insertOptions: "Insert options",
    insertOptionsLabel: "Insert Options",
    insertAsCubeFormulas: "Insert as CUBE formulas",
    addKpiToReport: "Add KPI value to report",
    removeKpiFromReport: "Remove KPI value from report",
    loadingStatus: "Loading KPI status...",
    evaluationFailed: "KPI evaluation failed.",
    unavailable: "This KPI is unavailable in the current published scope.",
    detailDescription: "Description",
    detailValue: "Value",
    detailGoal: "Goal",
    detailCurrent: "Current",
    detailTarget: "Target",
    detailStatus: "Status",
    detailTrend: "Trend",
    detailGraphic: "Graphic",
    detailWeight: "Weight",
    detailFolder: "Folder",
    detailCertification: "Certification",
    insertFullRow: "Insert Full KPI Row",
    insertFullRowDesc: "Name | Value | Goal | Status",
    insertValueOnly: "Insert Value Only",
    insertValueOnlyDesc: "Single cell with KPI value",
    insertValueGoal: "Insert Value + Goal",
    insertValueGoalDesc: "Two cells: value and goal",
    insertTrend: "Insert Trend",
    insertTrendDesc: "Numeric trend code (1 improving, 0 stable, -1 declining)",
    insertStatusIcon: "Insert Status Icon",
    insertStatusIconDesc: "Traffic light status indicator",
    // Bug-6729: insertTrendIcon/insertTrendIconDesc removed (dead keys).
    insertKpiCard: "Insert KPI Card",
    insertKpiCardDesc: "Formatted card with all details",
    insertFormulaRef: "Insert Formula Reference",
    insertFormulaRefDesc: "CUBEKPIMEMBER formula",
  },

  // ── Drill Through ──────────────────────────────────────────────────
  drill: {
    snapshot: "This table is a snapshot. Drill from the original cell again to get current rows.",
    insertSheet: "Insert loaded rows at active cell",
    title: "Drill Through",
    copyTsv: "Copy TSV",
    accessChanged: "Drill access changed. Refresh the original result before drilling into this cell.",
    modelChanged: "The model changed. Refresh the original result before drilling into this cell.",
    insertAll: "Insert all detail rows",
    partial: "Partial data. More rows match this cell.",
    cached: "Cached result",
    refreshFailed: "Latest refresh failed",
    invalidated: "Source updated",
    published: "Oldest working table published",
    live: "Current live data",
    stale: "Stale data",
    refreshed: "Last refreshed",
    copyFailed: "Could not copy the drill rows. Check clipboard access.",
    incomplete: "The service could not return every row. Nothing was inserted. Narrow the filters or ask the modeller to include the full primary key in the detail columns.",
    prev: "Prev",
    next: "Next",
    loadMore: "Load more rows...",
    rowSecurityDenied: "Your row-level security permissions do not grant you access to any of the underlying rows for this cell. This is a permissions restriction, not an absence of detail. Contact your administrator if you believe you should have access.",
    detailRows: "Detail rows",
    requestFailed: "The drill-through request could not be completed. Check your connection and try again.",
    moreAvailable: " (more available)",
    moreNotLoadable: " (partial data, no continuation available)",
    drillPaths: "Drill paths",
  },

  // ── Table Refresh ──────────────────────────────────────────────────
  tableRefresh: {
    refreshSheetData: "Refresh sheet data",
    refreshSheetDataAria: "Re-run all Tessallite tables on the active sheet",
    noTables: "No refreshable Tessallite tables on this sheet.",
    refreshing: "Refreshing tables...",
    noModelSelected: "No model selected. Open the Tessallite panel and select a model first.",
    agentSourceSkip: "Inserted from the Ask tab. Re-run the question from the conversational agent.",
    noStoredHeadersSkip: "Table predates refresh support (no stored column layout). Re-insert it to enable refresh.",
    pivotedSkip: "Cross-tab tables cannot be refreshed automatically. Re-run from Report Builder.",
    missingDimensionIdentitySkip: "The saved table has no identity for its shared dimensions. Re-insert it from Report Builder to enable refresh.",
    concurrentModificationSkip: "A concurrent change was detected during refresh; the table was skipped to avoid stale data.",
    metadataModifiedSkip: "The table's metadata was modified during refresh; skipped to avoid stale data.",
    provenanceWriteBackFailed: "The table data was refreshed, but its saved query details could not be updated. A future refresh may not work until you re-insert it.",
    tableResizedSkip: "The table changed size or position since the sheet was scanned (rows may have been added or removed nearby); it was skipped to avoid overwriting cells outside it. Refresh again.",
    // Bug-7397 R12-5: these seven reasons used to be hard-coded English string
    // literals inside tableRefresh.ts. They became user-visible when the
    // skipped/warning details surface was wired up, so they now follow the same
    // convention as every other reason above.
    projectMismatchSkip: "Table belongs to a different project than the active session.",
    modelMismatchSkip: "Table belongs to a different model than the active session.",
    legacyRecordUnprovenSkip: "This table was recorded by an earlier version of the add-in, and its record no longer matches the table's columns. Insert the report again to refresh it.",
    corruptedQuerySkip: "The table's saved query is corrupted and cannot be re-run. Re-insert the table.",
    executionFailedSkip: "The query could not be re-run. Check your connection and try again.",
    noResultsSkip: "The query returned no rows, so the table was left unchanged.",
    corruptedHeadersSkip: "The table's saved column layout is corrupted. Re-insert the table.",
    writeFailedSkip: "The refreshed data could not be written to the table. The table was left unchanged.",
    partialRewriteWarning: "Excel reported an error part-way through rewriting this table, so it may hold a mix of old and new rows. Check it, then refresh again.",
    sheetProtectedSkip: "This table is on a protected sheet, so it was left unchanged. Unprotect the sheet, then refresh again.",
    lockBusySkip: "Another Excel operation was still working on these cells. Nothing was changed - try refreshing again.",
    // Bug-8424: Excel would not hand back the table's saved query details this
    // time. Nothing was changed, and the next refresh reads them again.
    metadataFetchFailedSkip: "Excel could not read this table's saved query details, so it was left unchanged. This is usually temporary - try refreshing again.",
    growthZoneOccupiedSkip: "The query now returns more rows than the table has room for, and the cells directly below it are not empty. The table was left unchanged so your own content is not overwritten. Clear or move those cells, then refresh again.",
    // DR-01 (Bug-10260): a deny-all refresh is a permission outcome, never data.
    rowSecurityDeniedSkip: "Your current access does not allow any rows of this data, so the table was left unchanged. The values shown are from the previous refresh, not a result for your current access.",
    partialResultWarning: "The table was refreshed, but the result is partial: more matching rows exist than were returned. The footer below the table is marked PARTIAL DATA.",
    partialResultNoFooterWarning: "The table was refreshed, but the result is partial and the table has no Tessallite footer to mark it. Re-insert the table to restore the footer.",
    // DR-05 (Bug-10264): the source tables were refreshed; a dependent PivotTable was not.
    pivotRefreshFailedWarning: "This PivotTable could not be refreshed and may still show the previous data. Select it and use PivotTable > Refresh in Excel.",
    pivotListFailedWarning: "Excel could not identify all PivotTables that use the updated tables. Select each dependent PivotTable and use PivotTable Analyze > Refresh in Excel.",
    pivotListFailedName: "PivotTables",
    // Bug-7397 R12-5: the details surface for skipped/warned tables.
    detailsShow: "Show details",
    detailsHide: "Hide details",
    detailsTitle: "Refresh details",
    detailsSkippedGroup: "Skipped",
    detailsWarningGroup: "Needs a look",
  },

  // ── Insert Mode ───────────────────────────────────────────────────
  insertMode: {
    label: "Insert mode",
    live: "Live",
    static: "Static",
    liveDescription: "Insert TESSALLITE.* formulas that update on refresh",
    staticDescription: "Insert the current value as a static number",
  },

  // ── Report Builder ──────────────────────────────────────────────────
  reportBuilder: {
    refreshValues: "Refresh",
    modelLabel: "Model",
    searchFields: "Search fields",
    certifiedHint: "Show certified fields only",
    certified: "Certified",
    modelSelectorAria: "Model selector",
    sortBy: "Sort by",
    sortDirection: "Sort direction",
    sortNone: "None",
    sortAscending: "Ascending",
    sortDescending: "Descending",
    availableFields: "Available fields",
    availableFieldsHint: "Click a field's zone icon to place it above.",
    searchPlaceholder: "Search measures, KPIs, lists, dimensions...",
    certifiedOnly: "Certified only",
    cubeButton: "Advanced: CUBE",
    connectButton: "Connect",
    traceButton: "Trace",
    incompatibleFields: "Selected fields are not compatible",
    fieldBeingAdded: "A field is still being added. Insert when it appears in the report.",
    filterOnlyMeasure: "(filter only)",
    removeIncompatibleTable: "Remove incompatible fields before inserting this report.",
    removeIncompatibleChart: "Remove incompatible fields before inserting this chart.",
    removeIncompatiblePivot: "Remove incompatible fields before inserting a local PivotTable.",
    staleDialogTitle: "Stale Entities Detected",
    staleDialogDescription: "The following entities used in this workbook have changed on the server. Formulas referencing these entities may return outdated results.",
    staleKpi: "KPI",
    staleNamedSet: "Named Set",
    staleDeleted: "Deleted from server",
    staleDeprecated: "Deprecated",
    staleDefinitionUpdated: "Definition updated",
    staleCells: "cells:",
    staleLater: "Later",
    staleAcceptCurrent: "Accept Current",
  },

  // ── Provenance footer (Bug-7417) ───────────────────────────────────
  // The attribution row written below an inserted table. Filters and ordering
  // make the inserted data self-describing so a reader can see exactly which
  // slice and sort produced the numbers, not just the model/persona/time.
  provenance: {
    source: "Source: Tessallite",
    model: "Model",
    viewingAs: "Viewing as",
    filters: "Filters",
    listUnavailable: "The named list has changed or its complete membership is unavailable. Check the list before refreshing.",
    rowLimit: "Row limit",
    requestedLimit: "Requested rows",
    sortedBy: "Sorted by",
    completeResult: "Result status: Complete",
    // BA-02: header labels for NULL and empty-text members in a cross-tab.
    nullMember: "(null)",
    emptyMember: "(empty)",
    unknownResult: "Result status: Unknown",
    // Leading marker of a footer whose result is partial. The refresh path
    // recognises a footer by this marker as well as by `source`.
    partialDataPrefix: "⚠ PARTIAL DATA — ",
  },

  // ── Zone Mapping Grid ──────────────────────────────────────────────
  zone: {
    empty: "Empty",
    buildReport: "Build report",
    buildReportHint: "Pick fields, then insert into Excel.",
    clearLayout: "Clear layout",
    clearLayoutAria: "Clear report layout",
    templates: "Templates",
    valuesLabel: "Values",
    valuesHint: "Add measures or KPIs",
    rowsLabel: "Rows",
    rowsHint: "Add dimensions",
    columnsLabel: "Columns",
    columnsHint: "Optional split",
    filtersLabel: "Filters",
    filtersHint: "Optional criteria",
    tableButton: "Table",
    chartButton: "Chart",
    pivotButton: "Pivot",
    addMeasureHint: "Add at least one measure to enable insert actions.",
    filterChipHint: "Select a filter chip to set operator and values.",
    compatibleDimensions: "Compatible dimensions:",
  },

  // ── Filter Dialog ──────────────────────────────────────────────────
  filter: {
    dialogTitlePrefix: "Filter:",
    operatorLabel: "Operator",
    equals: "Equals",
    notEquals: "Not Equals",
    contains: "Contains",
    notContains: "Not Contains",
    greaterThan: "Greater Than",
    lessThan: "Less Than",
    gte: "At least",
    lte: "At most",
    is_null: "Is null",
    is_not_null: "Is not null",
    emptyText: "Is empty text",
    dateRange: "Date Range",
    inSet: "In Set",
    value: "Value",
    chooseValue: "Choose one filter value",
    valuesComma: "Values (comma-separated)",
    enterTwoDates: "Enter two dates: start, end",
    enterSingleValue: "Enter one value. Use In Set to match several values.",
    enterValuesSeparated: 'Separate values with commas. Put a value that contains a comma in double quotes, like "Acme, Inc.".',
    invalidValueList: "Enter a comma-separated list with no blank entries. Close quoted values and double any quotes inside them.",
    cancel: "Cancel",
    done: "Done",
    apply: "Apply",
    enterFilterValue: "Enter a filter value.",
  },

  // ── Insert Actions ─────────────────────────────────────────────────
  insertActions: {
    insertTable: "Insert Table",
    chart: "Chart",
    localPivot: "Local Pivot",
    cubeFormulas: "CUBE formulas",
    liveConnection: "Live connection",
    showQuery: "Show Query",
  },

  // ── Cube Formula Wizard ────────────────────────────────────────────
  cubeWizard: {
    title: "Cube Function Wizard",
    measureLabel: "Measure",
    filterOptional: "Filter (optional)",
    none: "None",
    noDimensionsAvailable: "No compatible dimensions are available for this measure.",
    previousPage: "Previous members",
    nextPage: "More members",
    activeCell: "Active cell",
    memberLabel: "Member",
    noMembers: "No members found for this dimension.",
    membersDenied: "Your row-security permissions do not allow any members from this dimension.",
    membersLoadFailed: "Members could not be loaded. Try selecting the dimension again.",
    targetCell: "Target cell",
    connectionHint: "CUBE formulas resolve against a workbook connection named \"{connectionName}\". If you have not set one up yet, open Report Builder and use \"Live connection\" to create it. Excel shows #N/A or #NAME? if the connection is missing.",
    validating: "Validating...",
    measureNotFound: "Selected measure not found in model",
    dimensionNotFound: "Selected dimension not found in model",
    selectMember: "Select a member for the dimension filter, or remove the filter",
    memberUnavailable: "Selected member is no longer available for this dimension",
    cancel: "Cancel",
    back: "Back",
    next: "Next",
    insertFormula: "Insert Formula",
  },

  // ── Live Connection Wizard ─────────────────────────────────────────
  liveConnection: {
    title: "Live XMLA Connection",
    stepStart: "Start",
    // Bug-6727: renamed from "Manual Setup" — the primary flow now uses the
    // Server-name path, not the raw connection-string paste.
    stepConnect: "Connect",
    stepVerify: "Verify",
    description: "A live XMLA connection lets Excel PivotTables query Tessallite directly. You create the connection in Excel using the server address below, then use Excel's native PivotTable dialog.",
    note: "Note: Excel does not let an add-in create connections or PivotTables programmatically, so these steps are done in Excel's own dialogs.",
    xmlaUsernameLabel: "XMLA Username (email)",
    xmlaUsernameRequired: "Username is required.",
    xmlaUsernameInvalid: "Username contains invalid characters.",
    credentialNote: "Excel will prompt for your password when the connection is first used. Credentials are never stored in the workbook file.",
    // Bug-6727: Server-name flow instructions (replaces old raw-string paste).
    serverFlowTitle: "Create the connection in Excel:",
    serverStep1Prefix: "Go to ",
    serverStep1Bold: "Data > Get Data > From Database > From Analysis Services",
    serverStep2: "In the dialog that opens, paste the server address below into the Server name field.",
    serverStep3Prefix: "Server name: ",
    serverStep4Prefix: "Check ",
    serverStep4Bold: "\"Only Create Connection\"",
    serverStep5: "Click OK. Excel will prompt for your username and password.",
    copy: "Copy",
    // Bug-6727: advanced section for the raw MSOLAP connection string.
    advancedToggle: "Advanced: raw connection string",
    advancedNote: "If the server-name approach does not work (e.g. older Excel versions), you can create the connection using a raw MSOLAP connection string instead. Paste it into the connection dialog's connection-string field.",
    copyConnectionString: "Copy connection string",
    setupUnverified: "Setup instructions completed — connection not verified",
    nativeConnectionScope: "This task pane cannot inspect Excel's native workbook connections. The model and persona saved in the add-in are separate from the native XMLA connection; changing them does not rebind an existing workbook connection.",
    verifyTitle: "Check, confirm, then verify the native connection before relying on it:",
    verifyKnownValue: "Once the workbook has saved your confirmation, close this wizard. In the add-in's CUBE Formula Wizard, insert a CUBEVALUE for a measure whose total you already know.",
    verifyResult: "Confirm the formula returns the expected number, not #NAME?, #N/A, or a different total.",
    verifyRefresh: "Use Data > Refresh All and confirm the same expected number remains.",
    confirmSetup: "I have set up this connection",
    connectionRecorded: "This workbook records its \"Tessallite\" connection as using this address and catalog. The add-in cannot check the connection itself; it inserts CUBE formulas for this model, persona and fact group only.",
    recordFailed: "The workbook could not save the connection setup. Try again; CUBE formulas are not inserted or drilled until it is saved.",
    continueWithdraws: "Continuing withdraws this workbook's confirmed connection. CUBE formulas are not inserted or drilled until you confirm the new setup on the last step, even if you close this wizard before then.",
    withdrawFailed: "The workbook could not save its settings, so its confirmed connection could not be withdrawn. Do not change the \"Tessallite\" connection; try again.",
    pivotInstructions: "To build a live PivotTable:",
    pivotStep1Prefix: "Go to ",
    pivotStep1Bold: "Insert > PivotTable",
    pivotStep2Prefix: "Select ",
    pivotStep2Bold: "\"Use an external data source\"",
    pivotStep3Prefix: "Click ",
    pivotStep3Bold: "\"Choose Connection\"",
    pivotStep4Prefix: "Select the ",
    pivotStep4Suffix: " connection",
    pivotStep5: "Choose where to place the PivotTable and click OK",
    close: "Close",
    next: "Next",
    back: "Back",
  },

  // ── Query Trace ────────────────────────────────────────────────────
  trace: {
    unknownRoute: "Other route",
    title: "Query Trace",
    semanticQuery: "Semantic query",
    description: "The semantic query above is sent to the query-router. The route above is the server's decision — whether the report was answered from an accelerated aggregate/pocket table or the source database — with the rewritten SQL it ran. SQL generation, aggregate routing, and dialect translation are performed server-side.",
    emptyState: "Execute a query in Report Builder to view its trace. Add measures to Values and run Insert Table or Insert Chart.",
    close: "Close",
    sqlRedacted: "The physical SQL is available to model builders and administrators. You can see the route decision above, but not the physical table names or the row-security filters the server applied. Ask your administrator if you need this detail.",
  },

  // ── Glossary ───────────────────────────────────────────────────────
  glossary: {
    title: "Glossary",
    searchPlaceholder: "Search glossary terms...",
    noMatch: "No matching glossary entries",
    noEntries: "No glossary entries available",
    synonyms: "Synonyms:",
  },

  // ── Profile Switcher ───────────────────────────────────────────────
  profileSwitcher: {
    title: "Connection Profiles",
    switchProfileAria: "Switch profile",
    noSaved: "No saved connections",
    signOut: "Sign Out",
    removeTitle: "Remove Profile",
    removeConfirmation: "This will remove the saved connection. You can log in again to restore it. Continue?",
    cancel: "Cancel",
    remove: "Remove",
  },

  // ── Persona Dropdown ───────────────────────────────────────────────
  persona: {
    label: "Persona:",
    default: "Default",
    groupLabel: "Fact group",
    automatic: "Automatic (current access)",
    unavailable: "Selected context unavailable",
    groupLoading: "Loading fact groups…",
    groupError: "Fact-group metadata unavailable. Retry before querying.",
  },

  // ── Diagnostics Panel ──────────────────────────────────────────────
  diagnostics: {
    title: "Diagnostics",
    closeAria: "Close diagnostics",
    environment: "Environment",
    version: "Version",
    excelHost: "Excel Host",
    eventLog: "Event Log",
    colTime: "Time",
    colType: "Type",
    colDetail: "Detail",
    clearLog: "Clear Log",
    runSpike: "Run Spike",
    running: "Running...",
    copyDiagnostics: "Copy Diagnostics",
    copied: "Copied",
    compatibilitySpike: "Compatibility Spike",
    spikeConfirmTitle: "Run compatibility spike?",
    spikeConfirmDescription: "The spike checks whether this Excel host supports tables, charts and CUBE formulas. It writes its test data into a temporary hidden worksheet that is deleted immediately afterwards, and reads (but does not change) your current cell selection. Your workbook content is not modified.",
    cancel: "Cancel",
    spikeRunnerFailed: "Spike runner failed",
    unknownPlatform: "Unknown",
    spikeUnknown: "unknown",
    spikeSkipped: "skipped",
  },

  // ── Chat Shell ─────────────────────────────────────────────────────
  chatShell: {
    newConversation: "New conversation",
    conversationHistory: "Conversation history",
    deleteTitle: "Delete Conversation",
    deleteConfirmation: "This action cannot be undone. Delete this conversation?",
    cancel: "Cancel",
    delete: "Delete",
    unavailableTitle: "Conversational analytics unavailable",
    unavailableDescription: "Contact your Tessallite administrator to configure an LLM provider.",
    composerPlaceholder: "Ask a question about your data...",
  },

  // ── Answer pop-out ──────────────────────────────────────────────────
  chartPopout: {
    action: "Pop out",
    tooltip: "Open this answer in a resizable window",
    loading: "Loading...",
    empty: "This answer has nothing to show.",
    alreadyOpen: "An answer window is already open. Close it and try again.",
    openFailed: "The answer window could not be opened.",
    closeFailed: "Close this window from its title bar.",
    // Toolbar in the popped-out window.
    save: "Save",
    copy: "Copy",
    close: "Close",
    saveExcel: "Excel",
    saveCsv: "CSV",
    saveTsv: "TSV",
    saveSvg: "SVG",
    savePng: "PNG",
    // Outcomes. Every save and copy reports one of these, so a refusal by the
    // browser or the host is visible rather than a click that did nothing.
    copiedTable: "Table copied. Paste into a sheet to get a grid with headers.",
    copiedChart: "Chart copied as an image.",
    copyFailed: "The clipboard is not available in this window.",
    savedFile: "Saved.",
    saveFailed: "The file could not be saved.",
    openedInExcel: "Opened in a new Excel workbook. Use Excel's Save to keep it.",
    openingInExcel: "Opening in Excel...",
    workbookFailed: "Excel could not open the workbook.",
    chartNotReady: "The chart is still drawing. Try again in a moment.",
    partialExportBlocked: "This window shows a partial result. Save and Copy require the full result.",
    openedAt: "Answer window opened",
    queryUnavailable: "Filter and order details unavailable",
    workbookLimit: "The answer exceeds Excel’s worksheet or cell size limit. Save as CSV or TSV.",
    partialChart: "Partial chart",
    partialChartExport: "This chart displays part of the answer. Saved and copied images are labeled Partial chart.",
    unknownExportBlocked: "The completeness of this result could not be verified. Save and Copy require the full result.",
    missingNumberTypes: "The saved result is missing column types. Run the question again before saving or copying.",
  },

  // ── Error Boundary ──────────────────────────────────────────────────
  errorBoundary: {
    title: "Something went wrong",
    description: "The plugin encountered an unexpected error. Please close and reopen the task pane to try again.",
    persistNote: "If the problem persists, contact your Tessallite administrator.",
  },

  // ── Common ──────────────────────────────────────────────────────────
  common: {
    search: "Search...",
    clearSearch: "Clear search",
    cancel: "Cancel",
    close: "Close",
    continue: "Continue",
    membersTruncated: "Only part of the member list is shown.",
  },
} as const;

export const strings = localizeObject(englishStrings);

/**
 * Bug-6697 / Bug-6709: the shared post-insert clause for every CUBE-formula
 * toast. Office.js cannot detect or create workbook OLAP connections
 * (F-025-18/21), so connection health is permanently unknowable from the
 * add-in -- every completed CUBE/CUBESET/CUBEKPIMEMBER insert must state the
 * requirement instead of reporting a bare success. Single source so the
 * wording cannot drift between insert paths.
 */
const cubeFormulaConnectionRequirement = (connectionName: string) =>
  `CUBE formulas require a live data connection named "${connectionName}". If Excel shows #N/A or #NAME?, check the name and the server and catalog shown in Live Connection, then refresh the worksheet.`;

/**
 * Bug-6716: human phrasing per KPI insert mode. The toast previously
 * interpolated the internal mode enum (`mode.replace('_', ' ')`), leaking
 * tokens like "KPI kpi card inserted" / "KPI formula ref inserted" into user
 * copy. Unknown modes keep the mechanical fallback so a future mode is still
 * announced rather than silently unlabelled.
 */
const kpiModeInsertedLabels: Record<string, string> = {
  full_row: "Full KPI row inserted",
  value_only: "KPI value inserted",
  value_goal: "KPI value and goal inserted",
  status_only: "KPI status icon inserted",
  kpi_card: "KPI card inserted",
  formula_ref: "KPI formula reference inserted",
};

/**
 * Template strings that require interpolation. Each function accepts the
 * dynamic parts and returns the assembled English string. A future i18n
 * runtime would replace these with locale-aware formatters.
 */
export const templates = {
  provenance: {
    partialResult: (shown: number, minimum: number) =>
      `Result status: Partial (${shown.toLocaleString()} rows shown; at least ${minimum.toLocaleString()} exist)`,
  },
  tableRefresh: {
    refreshed: (count: number) => `Refreshed ${count} table${count !== 1 ? 's' : ''}.`,
    refreshedWithSkipped: (refreshed: number, skipped: number) =>
      `Refreshed ${refreshed} table${refreshed !== 1 ? 's' : ''}; ${skipped} skipped (see details).`,
    allSkipped: (skipped: number) => `All ${skipped} table${skipped !== 1 ? 's were' : ' was'} skipped. Check details for reasons.`,
    refreshedWithWarnings: (refreshed: number, warnings: number) =>
      `Refreshed ${refreshed} table${refreshed !== 1 ? 's' : ''}; ${warnings} with warnings (see details).`,
    refreshedWithSkippedAndWarnings: (refreshed: number, skipped: number, warnings: number) =>
      `Refreshed ${refreshed} table${refreshed !== 1 ? 's' : ''}; ${skipped} skipped, ${warnings} with warnings (see details).`,
    skippedDetail: (name: string, reason: string) => `${name}: ${reason}`,
    // Bug-7397 R12 R5: a table can end up ONLY in `warnings` (a rewrite that
    // failed part-way through is neither a clean refresh nor an untouched
    // skip). "Refreshed 0 tables; 1 with warnings" is accurate but reads as a
    // non-event; say plainly that something needs checking.
    warningsOnly: (warnings: number) =>
      `${warnings} table${warnings !== 1 ? 's need' : ' needs'} a look after the refresh (see details).`,
    // Bug-7397 R12-5: schema-drift reasons, moved out of tableRefresh.ts now
    // that skip reasons are shown to the user.
    columnCountChanged: () => 'Column count changed since the table was inserted (schema drift).',
    columnRenamed: (stored: string, returned: string) =>
      stored === returned
        ? `The field for column "${stored}" changed since the table was inserted (schema drift).`
        : `Column "${stored}" changed to "${returned}" (schema drift).`,
  },
  toasts: {
    chartSeriesLimit: (seriesCount: number, maxSeries: number) =>
      `This chart needs ${seriesCount.toLocaleString()} series. Excel supports up to ${maxSeries.toLocaleString()} per chart. ` +
      'Filter the members that become series or move a dimension from Columns to Rows. Insert the complete result as a table to keep every value.',
    // DR-02 (Bug-10261): refused before the grid is built; nothing was inserted.
    crossTabTooLarge: (rows: number, columns: number, maxColumns: number) =>
      `This cross-tab is too large to build: it would need ${rows.toLocaleString()} rows by ${columns.toLocaleString()} columns` +
      (columns > maxColumns ? `, and Excel allows at most ${maxColumns.toLocaleString()} columns` : '') +
      '. Nothing was inserted. Move a dimension from Columns to Rows to insert a flat table, or add filters to reduce the members.',
    insertedRows: (count: number) => `Inserted ${count} rows`,
    fullResultsRefreshed: (count: number) => `Full results retrieved — ${count} rows inserted`,
    // Bug-6737: the table data was written but a non-critical post-step
    // (metadata tagging or provenance footer) failed. The table is visible
    // and correct; provenance attribution may be missing.
    tableInsertedWithPostStepWarning: (count: number) => `Table inserted (${count} rows), but metadata or the worksheet notice could not be saved. Check the answer's completeness status before relying on these rows as a complete result.`,
    insertTruncatedWarning: (available: number, total: number) =>
      `Cannot insert: only ${available} of ${total} rows available. The full result could not be retrieved.`,
    insertRefetchFailed: (available: number, total: number) =>
      `Cannot insert: failed to fetch the full result (${total} rows). Only the ${available}-row preview is available.`,
    insertRefetchEmpty: (available: number, total: number) =>
      `Cannot insert: the full query returned no rows (expected ${total}). The ${available}-row preview may be stale.`,
    switchedPersona: (name: string) => `Switched to ${name} view`,
    // Bug-6697 / Bug-6709: Office.js exposes no API to detect or create a
    // workbook OLAP connection (F-025-18/21), so NO CUBE-formula insert can
    // ever verify it will resolve -- every completed insert must carry the
    // connection requirement instead of a bare success that leaves the user
    // to discover an unexplained #NAME?. All CUBE/CUBESET/CUBEKPIMEMBER insert
    // toasts below share this clause so the wording cannot drift.
    cubeValueFormulaInsertedNeedsConnection: (name: string) =>
      `CUBEVALUE formula inserted. ${cubeFormulaConnectionRequirement(name)}`,
    kpiModeInsertedNeedsConnection: (mode: string, name: string) =>
      `${kpiModeInsertedLabels[mode] ?? `KPI ${mode.replace('_', ' ')} inserted`}. ${cubeFormulaConnectionRequirement(name)}`,
    kpiFormulasInsertedNeedsConnection: (name: string) =>
      `KPI formulas inserted. ${cubeFormulaConnectionRequirement(name)}`,
    kpiEvaluationFailed: (name: string, reason: string) =>
      `Could not insert KPI "${name}". ${reason}`,
    scorecardEvaluationFailed: (name: string, reason: string) =>
      `Could not insert the scorecard because KPI "${name}" could not be evaluated. ${reason}`,
    scorecardInserted: (count: number) =>
      `KPI scorecard inserted (${count} KPIs).`,
    scorecardInsertedNeedsConnection: (count: number, name: string) =>
      `KPI scorecard inserted (${count} KPIs). ${cubeFormulaConnectionRequirement(name)}`,
    cubeDrillConnectionOtherScope: (endpoint: string, catalog: string) =>
      `Drill-through is unavailable for this CUBE formula: the workbook's "Tessallite" connection is recorded for server address "${endpoint}" and catalog "${catalog}", which is not the model, persona and fact group selected now, so the detail rows would not match the cell. Select that scope in the task pane to drill through it.`,
    nativeConnectionOtherScope: (endpoint: string, catalog: string) =>
      `No CUBE formula was inserted. This workbook's "Tessallite" connection is recorded for server address "${endpoint}" and catalog "${catalog}", which is not the model, persona and fact group selected now, so the formula would return that other scope's numbers. Use a TESSALLITE function, which needs no connection, or a separate workbook for this scope. Changing the workbook's connection would change every CUBE formula already in it.`,
    cubeSetFormulasInsertedNeedsConnection: (name: string) =>
      `CUBESET formulas inserted. ${cubeFormulaConnectionRequirement(name)}`,
    // Bug-6701 / Bug-6709: a custom/expression KPI (no value_measure_id)
    // cannot be staged in the pivot "Values" zone -- the zone query only
    // carries measure/dimension names. "Add KPI" reroutes it to the
    // KPI-native formula insert; this toast fires AFTER a completed insert
    // (never before -- the insert can be declined or cancelled) and explains
    // both the reroute and the connection requirement.
    customKpiRoutedToFormulaInserted: (kpiName: string, connectionName: string) =>
      `"${kpiName}" is a custom-expression KPI and cannot be added as a pivot value; a KPI value formula was inserted at the selected cell instead. ${cubeFormulaConnectionRequirement(connectionName)}`,
    // Bug-6721: the measure-backed-but-unresolvable edge (Bug-6719) must
    // state ITS true reason -- telling the user the KPI "is a
    // custom-expression KPI" would send them debugging the KPI type instead
    // of the deleted / persona-hidden value measure.
    kpiUnresolvableMeasureRoutedToFormulaInserted: (kpiName: string, connectionName: string) =>
      `"${kpiName}"'s value measure is not available in this view (it may have been deleted or hidden from your persona), so it cannot be added as a pivot value; a KPI value formula was inserted at the selected cell instead. ${cubeFormulaConnectionRequirement(connectionName)}`,
    resultTruncated: (limit: number) =>
      `Showing the first ${limit} rows — the result was capped. Add filters or a sort to narrow it.`,
    // Bug-6728: composite-expression KPIs cannot be served through CUBE
    // formulas -- their values are plugin-evaluated. Insert the evaluated
    // literal instead.
    compositeKpiFormulaInserted: (kpiName: string) =>
      `"${kpiName}" is a composite-expression KPI. A static evaluated value was inserted; it will not refresh automatically with the connection.`,
    compositeKpiScorecardNote: (names: string) =>
      `Composite-expression KPIs (${names}) were inserted as literal values — their values are calculated by the plugin and cannot be served through CUBE formulas.`,
    undeployedKpiFormulaWarning: (kpiName: string, connectionName: string) =>
      `"${kpiName}" is not yet deployed. Its CUBE formula will show #N/A until the KPI is deployed from the model builder. ${cubeFormulaConnectionRequirement(connectionName)}`,
    undeployedKpiScorecardWarning: (names: string) =>
      `The following KPIs are not yet deployed and their formulas will show #N/A until deployed: ${names}.`,
    // Bug-6738: some levels of a whole-hierarchy add could not be resolved.
    hierarchyPartialLevels: (hierName: string, unresolvedLevels: string[]) =>
      `Added hierarchy "${hierName}" but ${unresolvedLevels.length === 1 ? `level "${unresolvedLevels[0]}" could` : `levels ${unresolvedLevels.map(l => `"${l}"`).join(', ')} could`} not be resolved to a field.`,
    localPivotUnsafeMeasures: (measureNames: string[]) =>
      `Local PivotTable cannot be inserted because Excel would re-aggregate non-additive measure${measureNames.length === 1 ? '' : 's'}: ${measureNames.join(', ')}. Use Insert Table or CUBE formulas for these measures.`,
    localPivotUnconfirmedMeasures: (names: string[]) =>
      `Local PivotTable cannot be inserted because Tessallite cannot confirm that Excel may add up: ${names.join(', ')}. Use Insert Table instead.`,
  },
  app: {
    askAgent: (name: string) => `Ask ${name}`,
    viewingAsPersona: (name: string) => `Viewing as "${name}".`,
  },
  drill: {
    stepRowsLoaded: (count: number) => count === 1 ? '1 hierarchy row loaded' : count + ' hierarchy rows loaded',
    detailRowsLoaded: (count: number) => `${count} detail rows loaded`,
    page: (current: number, total: number) => `Page ${current}/${total}`,
  },
  insertActions: {
    dimensions: (rows: number, cols: number) => `${rows} rows x ${cols} columns`,
  },
  cubeWizard: {
    stepOf: (step: number, total: number) => `Step ${step} of ${total}`,
    readyToInsert: (cell: string) => `Ready to insert at ${cell}`,
    connectionHintWithName: (name: string) => strings.cubeWizard.connectionHint.replace('{connectionName}', name),
  },
  kpiPanel: {
    kpiCount: (count: number) => `${count} KPIs`,
    statusCount: (count: number, label: string) => `${count} ${label}`,
    trendHeader: (kpiName: string) => `${kpiName}_trend`,
  },
  kpiLibrary: {
    kpiCount: (count: number) => `KPIs (${count})`,
  },
  reportBuilder: {
    staleStatusChanged: (status: string) => `Status changed to ${status}`,
    topNLimit: (limit: number) => `Top ${limit.toLocaleString()} row limit`,
  },
  filter: {
    valueLabel: (kind: string) => `Value (${kind})`,
    enterSingle: (kind: string) => `Enter a single ${kind}`,
    notANumber: (value: string) => `"${value}" is not a number. Greater Than / Less Than need a numeric value here.`,
    notADate: (value: string) => `"${value}" is not a date. Greater Than / Less Than need a date here (e.g. 2025-06-01).`,
    datesReordered: (low: string, high: string) => `Dates were entered high-to-low — reordered to ${low} … ${high}.`,
  },
  diagnostics: {
    spikeHeading: (host: string, platform: string) => `Compatibility Spike — ${host} / ${platform}`,
    spikeFailed: (message: string) => `failed: ${message}`,
  },
  trace: {
    // Bug-7396: takes resolved display names, never raw ids. A name that
    // could not be resolved is omitted rather than falling back to a UUID.
    modelPersona: (modelName: string | null, personaName?: string | null) => {
      const parts: string[] = [];
      if (modelName) parts.push(`Model: ${modelName}`);
      if (personaName) parts.push(`Persona: ${personaName}`);
      return parts.join(' | ');
    },
  },
  chatShell: {
    deleteConversationAria: (title: string) => `Delete conversation ${title}`,
  },
  kpiCard: {
    detailsAria: (action: string, name: string) => `${action} details for ${name}`,
    valueVsGoal: (value: string, goal: string) => `${value} vs ${goal}`,
    // Bug-6708: accessible names for the per-KPI icon controls, so keyboard
    // and screen-reader users can identify WHICH KPI each button acts on.
    insertOptionsAria: (name: string) => `Insert options for ${name}`,
    insertAsCubeFormulasAria: (name: string) => `Insert ${name} as CUBE formulas`,
    addKpiToReportAria: (name: string) => `Add KPI ${name} value to report`,
    // Bug-6710: a staged (checked) KPI hid its icon cluster, so removing it
    // was row-click-only -- unreachable by keyboard.
    removeKpiFromReportAria: (name: string) => `Remove KPI ${name} value from report`,
  },
  // Bug-6710: accessible name for each field-library section's expand/collapse
  // chevron. The section header row stays a mouse-clickable convenience (like
  // the KPI/measure rows); the chevron IconButton is the keyboard path.
  // Bug-6712: the visible header labels live here too, so the section copy is
  // centralized instead of hardcoded per component.
  library: {
    toggleSectionAria: (expanded: boolean, section: string) =>
      `${expanded ? 'Collapse' : 'Expand'} the ${section} section`,
    measuresHeader: (count: number) => `Measures (${count})`,
    dimensionsHeader: (count: number) => `Dimensions (${count})`,
    namedSetsHeader: (count: number) => `Named Lists (${count})`,
    hierarchiesHeader: (count: number) => `Hierarchies (${count})`,
  },
  // Bug-6713: accessible name for the staged-measure remove control.
  measureCard: {
    removeFromValuesAria: (name: string) => `Remove ${name} from Values`,
    insertAsFunction: (name: string) => `Insert ${name} as formula`,
    insertAsCubeFormula: (name: string) => `Insert ${name} as CUBEVALUE formula`,
  },
  // Bug-6705: accessible name templates for MeasureCard detail toggle and add action.
  measureCardDetail: {
    detailsAria: (action: string, name: string) => interpolate(strings.fieldCard.detailsAria, { action, name }),
    addToValuesAria: (name: string) => `Add ${name} to Values`,
    addToFilterAria: (name: string) => `Add ${name} to Filter`,
  },
  fieldCard: {
    previewMembersAria: (name: string) => interpolate(strings.fieldCard.previewMembersAria, { name }),
    addToColumnsAria: (name: string) => `Add ${name} to Columns`,
  },
  // Accessible names for the hierarchy "Rows" assign actions (Bug-6708 class).
  hierarchyCard: {
    addToRowsAria: (name: string) => interpolate(strings.fieldCard.addToRowsAria, { name }),
    addLevelToRowsAria: (hierarchyName: string, levelName: string) =>
      `Add ${hierarchyName} level ${levelName} to Rows`,
  },
  confirm: {
    overwriteCells: (count: number) => `This will overwrite ${count} cells. Continue?`,
    overwriteRowsCols: (rows: number, cols: number) => `This will overwrite ${rows} rows x ${cols} columns. Continue?`,
    overwriteRowByColsLabel: (rows: number, cols: number) =>
      `This will overwrite ${rows} row${rows > 1 ? 's' : ''} x ${cols} columns. Continue?`,
    largeCubeInsert: (count: string) =>
      `Insert ${count} live formulas? Recalculation can make Excel unresponsive.`,
    largeResult: (rowCount: string, threshold: string) =>
      `This result contains ${rowCount} rows, which exceeds ${threshold}. Inserting may cause Excel to become unresponsive. Continue?`,
  },
  liveConnection: {
    // Bug-6707: every generated CUBE formula hard-requires a workbook
    // connection literally named TESSALLITE_CONNECTION_NAME (F-025-10).
    // Excel's Data Connection Wizard defaults the friendly name from the
    // server/catalog, so without this explicit step a user who follows the
    // manual setup verbatim still ends at #NAME? formulas.
    connectionNameInstruction: (name: string) =>
      `Important: on the last page of Excel's connection wizard, set the connection's Friendly Name to exactly "${name}" (no quotes). CUBE formulas inserted by this add-in only resolve against a connection with that exact name. For an existing connection, rename it via Data > Queries & Connections > Connections > Properties.`,
    quotedName: (name: string) => `"${name}"`,
    verifyConnection: (name: string, endpoint: string, catalog: string) =>
      `Open Data > Queries & Connections > Connections > Properties. Confirm the connection name is exactly "${name}" and its Definition uses server address "${endpoint}" and catalog "${catalog}".`,
    otherScopeRecorded: (endpoint: string, catalog: string) =>
      `This workbook's "Tessallite" connection is recorded as using server address "${endpoint}" and catalog "${catalog}". Every CUBE formula in the workbook uses that one connection, so pointing it at the address above changes what the formulas already in the workbook return. For another model, persona or fact group, use a separate workbook or the TESSALLITE functions, which need no connection. Continue only if you mean to change the connection.`,
    verifyConfirm: (button: string) =>
      `Press "${button}" below. This saves your setup in the workbook so the add-in inserts CUBE formulas for this model, persona and fact group; it does not prove the connection works.`,
  },
  namedSet: {
    moreMembers: (count: number) => '...and ' + count + ' more',
    dynamicTruncated: (name: string, shown: number, total: number) => `"${name}" is a dynamic set with more members than can be captured in a zone (showing ${shown} of ${total}). Use "Insert as CUBESET" for the full, live set.`,
    truncated: (name: string, total: number, shown: number) => `"${name}" has more members (${total}) than can be captured in a zone (only ${shown} would bind), so the result would under-count. Use "Insert as CUBESET" for the full set.`,
    incompleteKeys: (name: string) => `"${name}" contains members without text keys. Insert it as CUBESET, or filter the blank member separately.`,
  },
} as const;
