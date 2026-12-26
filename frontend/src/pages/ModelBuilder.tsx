import { lazy, Suspense, useCallback, useEffect, useMemo, useRef } from "react";
import { safeLocalGet } from "../utils/safeLocalStorage";
import type { AxiosError } from "axios";
import PanelErrorBoundary from "../components/Builder/PanelErrorBoundary";
import { useT } from "../i18n";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, CircularProgress, Tab, Tabs, Typography } from "@mui/material";
import {
  useModel,
  useModelPolicyAccess,
  useProject,
  useSources,
  useAllModelTables,
  useTargets,
  useHierarchies,
  useDimensions,
  useMeasures,
  useJoins,
  useAggregates,
  usePockets,
  useFactGroups,
} from "../api/hooks";
import { modelsApi } from "../api/client";
import { useBuilderStore, PANEL_IDS, type PanelId } from "../store/builderStore";
import { useModelEditorStore } from "../store/useModelEditorStore";
import UnsavedChangesGuard from "../components/Builder/UnsavedChangesGuard";
import ServerDraftSync from "../components/Builder/ServerDraftSync";
import { useState } from "react";
import Canvas from "../components/Builder/Canvas";
import Drawer from "../components/Builder/Drawer";
import ModelBuilderHeader from "../components/Builder/header/ModelBuilderHeader";
import PersonaViewBanner from "../components/Builder/header/PersonaViewBanner";
import ModelSearchDialog from "../components/Builder/header/ModelSearchDialog";
import { CanvasHistoryContext, useBuilderHistory } from "../components/Builder/useHistoryVisit";
import ModelSetupChecklist from "../components/Builder/ModelSetupChecklist";
import { useVisitChecklistDismissal } from "../components/Builder/useVisitChecklistDismissal";
import { useModelBuilderChrome } from "../store/modelBuilderChrome";
import ShortcutHelpDialog from "../components/Builder/ShortcutHelpDialog";
import StatusBar from "../components/Builder/StatusBar";
import Toolbelt from "../components/Builder/Toolbelt";
import ValidationTray from "../components/Builder/ValidationTray";
import { useModelValidation } from "../components/Builder/useModelValidation";
import { useGlobalShortcuts } from "../hooks/useGlobalShortcuts";
import { extractApiError } from "../utils/extractApiError";

/**
 * Phase G1 code split — every drawer panel and the Model Health
 * tab are lazy-loaded. Canvas stays eager because it's the
 * default miniTab view; users see it on first navigation.
 * Everything else is pulled in on first interaction with the
 * toolbelt or the mini-tabs.
 */
const ModelHealthPanel = lazy(
  () => import("../components/ModelHealth/ModelHealthPanel"),
);
const UsageAnalyticsTab = lazy(
  () => import("../components/ModelHealth/UsageAnalyticsTab"),
);
const KpiScorecardTab = lazy(
  () => import("../components/ModelHealth/KpiScorecardTab"),
);
const NamedSetsScorecardTab = lazy(
  () => import("../components/ModelHealth/NamedSetsScorecardTab"),
);
const AggregatesPanel = lazy(() => import("../components/Panels/AggregatesPanel"));
const PocketTablesPanel = lazy(() => import("../components/Panels/PocketTablesPanel"));
const PersonasPanel = lazy(() => import("../components/Panels/PersonasPanel"));
const RowSecurityPanel = lazy(() => import("../components/Panels/RowSecurityPanel"));
const ConnectionsPanel = lazy(() => import("../components/Panels/ConnectionsPanel"));
const AlertsPanel = lazy(() => import("../components/Panels/AlertsPanel"));
const DiagnosticsPanel = lazy(() => import("../components/Panels/DiagnosticsPanel"));
const EndpointsPanel = lazy(() => import("../components/Panels/EndpointsPanel"));
const HierarchiesPanel = lazy(() => import("../components/Panels/HierarchiesPanel"));
const DimensionsPanel = lazy(() => import("../components/Panels/DimensionsPanel"));
const ConformedDimensionsPanel = lazy(() => import("../components/Panels/ConformedDimensionsPanel"));
const FactGroupsPanel = lazy(() => import("../components/Panels/FactGroupsPanel"));
const JoinsPanel = lazy(() => import("../components/Panels/JoinsPanel"));
const LineagePanel = lazy(() => import("../components/Panels/LineagePanel"));
const GlossaryPanel = lazy(() => import("../components/Panels/GlossaryPanel"));
const TranslationsPanel = lazy(() => import("../components/Panels/TranslationsPanel"));
const MeasuresPanel = lazy(() => import("../components/Panels/MeasuresPanel"));
const NamedSetsPanel = lazy(() => import("../components/Panels/NamedSetsPanel"));
const KpisPanel = lazy(() => import("../components/Panels/KpisPanel"));
const QueryPanel = lazy(() => import("../components/Panels/QueryPanel"));
const SavedQueriesPanel = lazy(() => import("../components/Panels/SavedQueriesPanel"));
const MeasureQueryPanel = lazy(() => import("../components/Panels/MeasureQueryPanel"));
const DataQualityPanel = lazy(() => import("../components/Panels/DataQualityPanel"));
const DataTagsPanel = lazy(() => import("../components/Panels/DataTagsPanel"));
const ImpactPanel = lazy(() => import("../components/Panels/ImpactPanel"));
const ImpactAnalysisPanel = lazy(() => import("../components/Panels/ImpactAnalysisPanel"));
const ModelConfigDrawer = lazy(() => import("../components/Settings/ModelConfigDrawer"));
const SourcesPanel = lazy(() => import("../components/Panels/SourcesPanel"));
const ParametersPanel = lazy(
  () => import("../components/Panels/ParametersPanel"),
);
const SchemaChangesPanel = lazy(
  () => import("../components/Builder/SchemaChangesPanel"),
);
const SchedulerPanel = lazy(() => import("../components/Panels/SchedulerPanel"));
const ScratchpadPanel = lazy(() => import("../components/Panels/ScratchpadPanel"));
const ModelDetailsPanel = lazy(() => import("../components/Panels/ModelDetailsPanel"));
const PublishedModelFields = lazy(() => import("../components/Panels/ModelDetails/PublishedModelFields"));

// Panels handled by dedicated ?panel= branches above (settings opens its own
// drawer; the aggregate-family ids route into the Aggregates panel via a tab
// map) — excluded from the generic deep-link allow-list so they aren't opened
// twice. Everything else in the PanelId union is deep-linkable. Deriving the
// set from PANEL_IDS (the single source of truth) instead of hand-maintaining
// a duplicate list keeps named-sets / saved-queries / alerts deep-linkable
// without drift (F-026-10).
const SPECIAL_DEEP_LINK_PANELS = new Set<PanelId>([
  "settings",
  "refresh",
  "predictive",
]);
const AGGREGATE_TAB_DEEP_LINKS: Record<string, "refresh" | "predictive" | "list"> = {
  refresh: "refresh",
  predictive: "predictive",
  statistics: "list",
  lifecycle: "list",
};
const DEEP_LINK_PANELS = new Set<PanelId>(
  PANEL_IDS.filter((id) => !SPECIAL_DEEP_LINK_PANELS.has(id)),
);

function PanelFallback() {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        p: 4,
      }}
    >
      <CircularProgress size={22} />
    </Box>
  );
}

function QueryTabContent() {
  const t = useT();
  const [mode, setMode] = useState<"pivot" | "freeform">("pivot");

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Tabs
        value={mode}
        onChange={(_, v) => setMode(v)}
        sx={{
          minHeight: 36,
          px: 2,
          borderBottom: 1,
          borderColor: "divider",
          "& .MuiTab-root": { minHeight: 36, py: 0, textTransform: "none" },
        }}
      >
        <Tab value="pivot" label={t("builder.pivotTable")} />
        <Tab value="freeform" label={t("builder.freeformQuery")} />
      </Tabs>
      <Box sx={{ flex: 1, overflow: "auto", p: mode === "freeform" ? 2 : 0 }}>
        {mode === "pivot" ? (
          <Suspense fallback={<PanelFallback />}>
            <MeasureQueryPanel />
          </Suspense>
        ) : (
          <Suspense fallback={<PanelFallback />}>
            <QueryPanel />
          </Suspense>
        )}
      </Box>
    </Box>
  );
}

function KpisTabContent({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const [sub, setSub] = useState<"dashboard" | "define">("dashboard");

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Tabs
        value={sub}
        onChange={(_, v) => setSub(v)}
        sx={{
          minHeight: 36,
          px: 2,
          borderBottom: 1,
          borderColor: "divider",
          "& .MuiTab-root": { minHeight: 36, py: 0, textTransform: "none" },
        }}
      >
        <Tab value="dashboard" label={t("builder.kpisDashboard")} />
        <Tab value="define" label={t("builder.kpisDefine")} />
      </Tabs>
      <Box sx={{ flex: 1, overflow: "auto" }}>
        {sub === "dashboard" ? (
          <Suspense fallback={<PanelFallback />}>
            <KpiScorecardTab projectId={projectId} modelId={modelId} />
          </Suspense>
        ) : (
          <Suspense fallback={<PanelFallback />}>
            <KpisPanel />
          </Suspense>
        )}
      </Box>
    </Box>
  );
}

// Bug-9091 (R2-B02): the named-sets drawer panel was authoring-only, so
// deployed_only never reached a viewer surface once it was threaded through
// the API. Mirrors KpisTabContent's dashboard/define split exactly — Define
// (NamedSetsPanel) stays the live authoring preview per the 2026-08-17
// F-026-20/F-026-07 decision.
function NamedSetsTabContent({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const [sub, setSub] = useState<"dashboard" | "define">("dashboard");

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Tabs
        value={sub}
        onChange={(_, v) => setSub(v)}
        sx={{
          minHeight: 36,
          px: 2,
          borderBottom: 1,
          borderColor: "divider",
          "& .MuiTab-root": { minHeight: 36, py: 0, textTransform: "none" },
        }}
      >
        <Tab value="dashboard" label={t("builder.namedSetsDashboard")} />
        <Tab value="define" label={t("builder.namedSetsDefine")} />
      </Tabs>
      <Box sx={{ flex: 1, overflow: "auto" }}>
        {sub === "dashboard" ? (
          <Suspense fallback={<PanelFallback />}>
            <NamedSetsScorecardTab projectId={projectId} modelId={modelId} />
          </Suspense>
        ) : (
          <Suspense fallback={<PanelFallback />}>
            <NamedSetsPanel />
          </Suspense>
        )}
      </Box>
    </Box>
  );
}

export default function ModelBuilder() {
  const { tenantId, projectId, modelId } = useParams<{
    tenantId: string;
    projectId: string;
    modelId: string;
  }>();
  const navigate = useNavigate();
  const resolvedTenantId = tenantId || safeLocalGet("tenant_id", "");

  const [searchParams, setSearchParams] = useSearchParams();
  const qc = useQueryClient();
  const t = useT();
  const reset = useBuilderStore((s) => s.reset);
  const activePanel = useBuilderStore((s) => s.activePanel);
  const openPanel = useBuilderStore((s) => s.openPanel);
  const miniTab = useBuilderStore((s) => s.miniTab);
  const setAggregateTab = useBuilderStore((s) => s.setAggregateTab);
  const selectedObjectId = useBuilderStore((s) => s.selectedObjectId);
  const selectedObjectType = useBuilderStore((s) => s.selectedObjectType);

  const setEditorModel = useModelEditorStore((s) => s.setModel);
  const clearEditorModel = useModelEditorStore((s) => s.clearModel);

  const setReadOnly = useBuilderStore((s) => s.setReadOnly);

  // Reset builder state on mount / model change
  useEffect(() => {
    reset({ preserveWorkingSelections: true });
    return () => reset({ preserveWorkingSelections: true });
  }, [projectId, modelId, reset]);

  // Propagate readOnly mode to the store so all panels can check it and
  // disable editing controls. Two independent sources force read-only:
  //  - the ?readonly=1 share-link parameter (Bug-5301);
  //  - a consumer role (model_viewer / viewer) that cannot author this model
  //    (Bug-8101 / F-104-01): the backend model detail returns
  //    caller_can_author=false, so the Model Builder opens read-only and the
  //    SAVE/DEPLOY/authoring controls are hidden. The backend remains
  //    authoritative — this only aligns the UI with the server gate.
  const isShareLinkReadOnly = searchParams.get("readonly") === "1";

  // Honour ?panel=<id> deep-links (e.g. Explorer "Lifecycle log" entry).
  // Runs after the reset effect on mount, opens the requested panel, then
  // strips the param so a manual close doesn't get re-opened by browser nav.
  useEffect(() => {
    const requested = searchParams.get("panel") ?? "";
    // The pivot's copied link carries only ?tab=pivot.
    const pivotLink = searchParams.get("tab") === "pivot";
    if (!requested && !pivotLink) return;
    if (requested === "settings") {
      setSettingsDrawerOpen(true);
    } else if (Object.prototype.hasOwnProperty.call(AGGREGATE_TAB_DEEP_LINKS, requested)) {
      setAggregateTab(AGGREGATE_TAB_DEEP_LINKS[requested]);
      openPanel("aggregates" as PanelId);
    } else if (DEEP_LINK_PANELS.has(requested as PanelId)) {
      openPanel(requested as PanelId);
    }
    if (pivotLink) {
      openPanel("measure-query" as PanelId);
    }
    const next = new URLSearchParams(searchParams);
    next.delete("panel");
    if (pivotLink) next.delete("tab");
    setSearchParams(next, { replace: true });
  }, [modelId, searchParams, setSearchParams, openPanel, setAggregateTab]);

  // Reset the editor's dirty/version pointers whenever the model changes.
  // The actual values come from the model fetch a few lines below; we
  // refresh them via setModel once the fetch resolves.
  useEffect(() => {
    if (!modelId) return;
    return () => clearEditorModel();
  }, [modelId, clearEditorModel]);

  // Parallel data fetches
  const project = useProject(projectId!);
  const model = useModel(projectId!, modelId!);
  const canReadModelPolicy = useModelPolicyAccess(projectId!, modelId!) === true;
  const canReadConnections = project.isSuccess && project.data.caller_can_author === true;
  const toolAccess = useMemo(() => ({
    canReadModelPolicy,
    canReadConnections,
  }), [canReadModelPolicy, canReadConnections]);
  const authoringModelId = canReadModelPolicy ? modelId! : "";
  const sources = useSources(projectId!, authoringModelId);
  const sourceIds = (sources.data ?? []).map((s) => s.id);
  const allTables = useAllModelTables(projectId!, authoringModelId, sourceIds);
  const targets = useTargets(projectId!, authoringModelId);
  const hierarchies = useHierarchies(projectId!, authoringModelId);
  const dimensions = useDimensions(projectId!, authoringModelId);
  const measures = useMeasures(projectId!, authoringModelId);
  const joins = useJoins(projectId!, authoringModelId);
  const aggregates = useAggregates(projectId!, authoringModelId);
  const pockets = usePockets(projectId!, authoringModelId);
  const factGroups = useFactGroups(projectId!, authoringModelId);

  const isReadOnly = isShareLinkReadOnly || !canReadModelPolicy;
  const history = useBuilderHistory(projectId!, modelId!, isReadOnly);
  useEffect(() => {
    setReadOnly(isReadOnly);
  }, [isReadOnly, setReadOnly]);

  // Only block the first load. Adding the first source has no previous tables
  // while the dependent table query is still in flight.
  const loadedTables = useRef<string | null>(null);
  const tableScope = JSON.stringify([projectId, modelId, canReadModelPolicy]);
  const isLoading =
    model.isLoading ||
    sources.isLoading ||
    (allTables.isLoading && loadedTables.current !== tableScope) ||
    targets.isLoading ||
    hierarchies.isLoading ||
    dimensions.isLoading ||
    measures.isLoading ||
    joins.isLoading ||
    aggregates.isLoading ||
    pockets.isLoading;

  useEffect(() => {
    loadedTables.current = isLoading ? null : tableScope;
  }, [isLoading, tableScope]);

  // Bug-7404: detect when any required query has failed. A completed 4xx/5xx
  // or network failure exits the loading state but leaves the data as
  // undefined -- the ?? [] fallbacks make it indistinguishable from a genuinely
  // empty model. Block the builder and show an error instead.
  const requiredQueries = [model, sources, allTables, targets, hierarchies, dimensions, measures, joins, aggregates, pockets];
  const failures = requiredQueries.filter((q) => q.isError);
  const statusOf = (error: unknown) => (error as AxiosError | null)?.response?.status;
  const statuses = failures.map((q) => statusOf(q.error));
  const projectStatus = statusOf(project.error);
  const projectRefusal = projectStatus === 403 ? "connections.requiresProjectModeller"
    : projectStatus === 404 ? "modelBuilder.projectNotFound" : null;
  const refusal = statuses.includes(403) ? "modelBuilder.accessDenied"
    : statuses.includes(404) ? "modelBuilder.notFound" : null;
  const hasError = failures.length > 0;

  // Validation tray producer (F-026-01): merges the structural validator's
  // model alerts with client-side structural rules into the builder store.
  useModelValidation(projectId!, modelId!, {
    tables: allTables.data ?? [],
    joins: joins.data ?? [],
    hasTarget: (targets.data?.length ?? 0) > 0,
    factGroups: factGroups.isSuccess ? (factGroups.data ?? []) : undefined,
    ready:
      !isLoading &&
      !allTables.isLoading &&
      joins.isSuccess &&
      targets.isSuccess,
  });

  // Hydrate the editor store with the model's current version pointers
  // when the model fetch resolves. The model-service decorates every
  // ModelResponse with last_saved_version_number and deployed_version_number
  // (see _resolve_version_numbers), so this read is authoritative — no
  // follow-up round-trip to /versions is needed to render the toolbar chip.
  // setModel preserves isDirty when the model ID is unchanged, so a
  // background refetch here refreshes the pointers without clearing edits
  // the user has made since the last save.
  useEffect(() => {
    if (!modelId || !model.data) return;
    setEditorModel({
      modelId,
      lastSavedVersion: model.data.last_saved_version_number ?? null,
      deployedVersion: model.data.deployed_version_number ?? null,
      lastDeployedAt: model.data.last_deployed_at ?? null,
      draftRevision: model.data.draft_revision ?? null,
    });
  }, [modelId, model.data, setEditorModel]);

  const [shortcutHelpOpen, setShortcutHelpOpen] = useState(false);
  // The setup checklist closes for this visit only; reopening the model shows it again.
  const checklistVisit = useVisitChecklistDismissal(modelId);
  const [settingsDrawerOpen, setSettingsDrawerOpen] = useState(false);
  // Canvas view controls (zoom/fit) — published by the Canvas on init so the
  // keyboard shortcuts can drive it (F-026-08). Held in a ref to avoid
  // re-rendering the page when the canvas mounts.
  const canvasViewControls = useRef<{
    zoomIn: () => void;
    zoomOut: () => void;
    fitView: () => void;
  } | null>(null);
  // Stable identity (Bug-6375): the ref target never changes, so this callback
  // has no reactive deps. A fresh identity each render would churn the Canvas's
  // publish/cleanup effect and null out the live zoom/fit controls.
  const handleViewControlsReady = useCallback(
    (c: { zoomIn: () => void; zoomOut: () => void; fitView: () => void } | null) => {
      canvasViewControls.current = c;
    },
    [],
  );
  const setGlobalMessage = useBuilderStore((s) => s.setGlobalMessage);
  const setSearchOpen = useModelBuilderChrome((s) => s.setSearchOpen);
  useGlobalShortcuts({
    openShortcutHelp: () => setShortcutHelpOpen(true),
    openSearch: () => setSearchOpen(true),
    onZoomIn: () => canvasViewControls.current?.zoomIn(),
    onZoomOut: () => canvasViewControls.current?.zoomOut(),
    onFitView: () => canvasViewControls.current?.fitView(),
  });

  const modelEnabled = (model.data?.status ?? "active") !== "disabled";
  const toggleModelEnabled = useMutation({
    mutationFn: (enabled: boolean) =>
      modelsApi.update(projectId!, modelId!, { status: enabled ? "active" : "disabled" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["models", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
    },
    // F-026-07: surface enable/disable failures (e.g. viewer-role 403, network)
    // instead of silently re-enabling the switch with no feedback.
    onError: (err) =>
      setGlobalMessage(
        extractApiError(err, t("modelBuilder.toggleEnabledFailed")),
        "error",
      ),
  });

  if (isLoading && !refusal) {
    return (
      <Box
        display="flex"
        alignItems="center"
        justifyContent="center"
        height="60vh"
        gap={2}
      >
        <CircularProgress size={28} />
        <Typography>{t("modelBuilder.loading")}</Typography>
        <Button variant="text" onClick={() => navigate(projectId ? `/?project=${encodeURIComponent(projectId)}` : "/")} data-testid="model-builder-explorer-exit">
          {t("nav.explorer")}
        </Button>
      </Box>
    );
  }

  // Bug-7404: block the builder and show an actionable error when any
  // required dataset failed to load, instead of rendering as a valid empty
  // model that masks auth failures, network errors, and 500s.
  if (hasError) {
    return (
      <Box
        display="flex"
        flexDirection="column"
        alignItems="center"
        justifyContent="center"
        height="60vh"
        gap={2}
      >
        <Alert severity="error" sx={{ maxWidth: 600 }}>
          {t(refusal ?? "modelBuilder.loadFailed")}
        </Alert>
        <Box sx={{ display: "flex", gap: 1 }}>
          <Button variant="outlined" onClick={() => navigate(projectId ? `/?project=${encodeURIComponent(projectId)}` : "/")} data-testid="model-builder-explorer-exit">
            {t("nav.explorer")}
          </Button>
          {!refusal && (
            <Button variant="outlined" onClick={() => failures.forEach((q) => void q.refetch())}>
              {t("modelBuilder.retry")}
            </Button>
          )}
        </Box>
      </Box>
    );
  }

  // Summary bar counts
  const sourceCount = sources.data?.length ?? 0;
  const tableCount = allTables.data?.length ?? 0;
  const dimCount = dimensions.data?.length ?? 0;
  const measCount = measures.data?.length ?? 0;
  const hierarchyCount = hierarchies.data?.length ?? 0;
  const joinCount = joins.data?.length ?? 0;
  const aggCount = aggregates.data?.length ?? 0;
  const pocketCount = pockets.data?.length ?? 0;
  const hasTarget = (targets.data?.length ?? 0) > 0;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      <ModelBuilderHeader
        projectId={projectId!}
        modelId={modelId!}
        projectSlug={project.data?.slug ?? ""}
        projectName={project.data?.display_name ?? project.data?.slug ?? ""}
        modelName={model.data?.display_name ?? t("builder.title")}
        isDeployed={Boolean(model.data?.deployed_version_id)}
        lastDeployedAt={model.data?.last_deployed_at as string | null | undefined}
        readOnly={isReadOnly}
        modelEnabled={modelEnabled}
        enabledTogglePending={toggleModelEnabled.isPending}
        onToggleEnabled={(enabled) => toggleModelEnabled.mutate(enabled)}
        onOpenSettings={() => setSettingsDrawerOpen(true)}
      />
      {miniTab !== "matrix" && (
        <PersonaViewBanner projectId={projectId!} modelId={modelId!} dimensions={dimensions.data} />
      )}

      {/* Main area */}
      <Box sx={{ display: "flex", flex: 1, overflow: "hidden" }}>
        {/* Toolbelt (icon strip) */}
        <Toolbelt {...toolAccess} />

        {/* Content area */}
        <Box
          sx={{
            flex: 1,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }}
        >
          <Box sx={{ flex: 1, overflow: "auto", position: "relative" }}>
            {miniTab === "canvas" && canReadConnections && !checklistVisit.dismissed && (
              <Box sx={{ position: "absolute", top: 12, right: 12, zIndex: 6 }}>
                <ModelSetupChecklist
                  key={modelId}
                  onClose={checklistVisit.dismiss}
                  projectId={projectId!}
                  modelId={modelId!}
                  readOnly={isReadOnly}
                  counts={{
                    tables: tableCount,
                    factTables: (allTables.data ?? []).filter((tb) => tb.table_type === "fact").length,
                    joins: joinCount,
                    dimensions: dimCount,
                    measures: measCount,
                    factGroups: factGroups.data?.length ?? 0,
                    deployed: Boolean(model.data?.deployed_version_id),
                  }}
                />
              </Box>
            )}
            <PanelErrorBoundary key={miniTab}>
              {miniTab === "kpi-scorecard" ? (
                <KpisTabContent projectId={projectId!} modelId={modelId!} />
              ) : miniTab === "matrix" ? (
                <Suspense fallback={<PanelFallback />}>
                  <ModelHealthPanel
                    projectId={projectId!}
                    modelId={modelId!}
                  />
                </Suspense>
              ) : miniTab === "analytics" ? (
                <Suspense fallback={<PanelFallback />}>
                  <UsageAnalyticsTab
                    projectId={projectId!}
                    modelId={modelId!}
                    canAuthor={canReadModelPolicy && !isShareLinkReadOnly}
                  />
                </Suspense>
              ) : miniTab === "query" || miniTab === "pivot" ? (
                <QueryTabContent />
              ) : !canReadModelPolicy ? (
                <Suspense fallback={<PanelFallback />}>
                  <PublishedModelFields />
                </Suspense>
              ) : (
                <CanvasHistoryContext.Provider value={history}>
                  <Canvas
                    projectId={projectId!}
                    modelId={modelId!}
                    tenantSlug={resolvedTenantId}
                    projectSlug={project.data?.slug ?? ""}
                    modelSlug={model.data?.slug ?? ""}
                    versionNumber={model.data?.last_saved_version_number ?? null}
                    tables={allTables.data ?? []}
                    joins={joins.data ?? []}
                    canvasLayout={model.data?.canvas_layout}
                    readOnly={isReadOnly}
                    onViewControlsReady={handleViewControlsReady}
                  />
                </CanvasHistoryContext.Provider>
              )}
            </PanelErrorBoundary>
          </Box>
          {miniTab === "canvas" && canReadModelPolicy ? (
            <>
              <ValidationTray />
              <StatusBar
                tableCount={tableCount}
                joinCount={joinCount}
                dimCount={dimCount}
                measCount={measCount}
                aggCount={aggCount}
                sourceCount={sourceCount}
                hierarchyCount={hierarchyCount}
                pocketCount={pocketCount}
                hasTarget={hasTarget}
                selectedName={
                  selectedObjectId && selectedObjectType
                    ? resolveSelectedName(
                        t,
                        selectedObjectId,
                        selectedObjectType,
                        allTables.data ?? [],
                        joins.data ?? [],
                      )
                    : null
                }
              />
            </>
          ) : null}
        </Box>
      </Box>

      {/* Drawer (context panel) — full-length overlay */}
      <Drawer>
        <PanelErrorBoundary panelName={activePanel ?? t("modelBuilder.panel")} key={activePanel}>
        <Suspense fallback={<PanelFallback />}>
          {activePanel === "connections" && (
            <>
              {project.isPending && <PanelFallback />}
              {project.isError && (
                <Alert severity="error" action={projectRefusal ? undefined :
                  <Button color="inherit" onClick={() => void project.refetch()}>{t("common.retry")}</Button>
                }>
                  {t(projectRefusal ?? "connections.loadFailed")}
                </Alert>
              )}
              {project.isSuccess && (canReadConnections
                ? <ConnectionsPanel />
                : <Alert severity="info">{t("connections.requiresProjectModeller")}</Alert>)}
            </>
          )}
          {activePanel === "sources" && canReadModelPolicy && <SourcesPanel />}
          {activePanel === "joins" && canReadModelPolicy && <JoinsPanel />}
          {activePanel === "hierarchies" && <HierarchiesPanel />}
          {activePanel === "dimensions" && <DimensionsPanel />}
          {activePanel === "conformed-dimensions" && <ConformedDimensionsPanel />}
          {activePanel === "fact-groups" && <FactGroupsPanel />}
          {activePanel === "measures" && <MeasuresPanel />}
          {activePanel === "aggregates" && canReadModelPolicy && <AggregatesPanel />}
          {activePanel === "parameters" && <ParametersPanel />}
          {activePanel === "data-quality" && <DataQualityPanel />}
          {activePanel === "pockets" && canReadModelPolicy && <PocketTablesPanel />}
          {activePanel === "personas" && <PersonasPanel readOnly={isReadOnly} />}
          {activePanel === "row-security" && (canReadModelPolicy
            ? <RowSecurityPanel readOnly={isReadOnly} />
            : <Alert severity="info">{t("modelBuilder.authoringPanelRequiresModeller")}</Alert>)}
          {activePanel === "data-tags" && <DataTagsPanel readOnly={isReadOnly} />}
          {activePanel === "impact" && <ImpactPanel />}
          {(activePanel === "impact-analysis" || activePanel === "lineage" || activePanel === "sources" ||
            activePanel === "joins" || activePanel === "aggregates" || activePanel === "pockets") && !canReadModelPolicy && (
            <Alert severity="info">{t("modelBuilder.authoringPanelRequiresModeller")}</Alert>
          )}
          {activePanel === "impact-analysis" && canReadModelPolicy && <ImpactAnalysisPanel />}
          {activePanel === "lineage" && canReadModelPolicy && <LineagePanel />}
          {activePanel === "alerts" && <AlertsPanel />}
          {activePanel === "diagnostics" && <DiagnosticsPanel />}
          {activePanel === "endpoints" && <EndpointsPanel />}
          {activePanel === "query" && <QueryPanel />}
          {activePanel === "measure-query" && <MeasureQueryPanel />}
          {activePanel === "saved-queries" && <SavedQueriesPanel />}
          {activePanel === "glossary" && <GlossaryPanel />}
          {activePanel === "translations" && canReadModelPolicy && <TranslationsPanel />}
          {activePanel === "named-sets" && (
            <NamedSetsTabContent projectId={projectId!} modelId={modelId!} />
          )}
          {activePanel === "scheduler" && <SchedulerPanel projectId={projectId!} modelId={modelId!} tenantId={resolvedTenantId} />}
          {activePanel === "schema-changes" && <SchemaChangesPanel />}
          {activePanel === "scratchpad" && <ScratchpadPanel />}
          {activePanel === "model-docs" && <ModelDetailsPanel canReadModelPolicy={canReadModelPolicy} />}
        </Suspense>
        </PanelErrorBoundary>
      </Drawer>

      <ModelSearchDialog
        projectId={projectId!}
        modelId={modelId!}
        toolAccess={toolAccess}
        tables={allTables.data ?? []}
        dimensions={dimensions.data ?? []}
        measures={measures.data ?? []}
        hierarchies={hierarchies.data ?? []}
        onOpenSettings={() => setSettingsDrawerOpen(true)}
      />
      <UnsavedChangesGuard />
      <ServerDraftSync projectId={projectId!} modelId={modelId!} canReadDraft={canReadModelPolicy} />
      <ShortcutHelpDialog
        open={shortcutHelpOpen}
        onClose={() => setShortcutHelpOpen(false)}
      />
      <Suspense fallback={null}>
        <ModelConfigDrawer
          projectId={projectId!}
          modelId={modelId!}
          modelName={model.data?.display_name ?? ""}
          open={settingsDrawerOpen}
          onClose={() => setSettingsDrawerOpen(false)}
        />
      </Suspense>
    </Box>
  );
}


function tableLabel(
  t: (key: string) => string,
  item: {
    display_name?: string | null;
    alias?: string | null;
    physical_name?: string | null;
  },
): string {
  return item.display_name || item.alias || item.physical_name || t("modelBuilder.unnamed");
}

function resolveSelectedName(
  t: (key: string) => string,
  id: string,
  type: string,
  tables: Array<{
    id: string;
    display_name?: string | null;
    alias?: string | null;
    physical_name?: string | null;
  }>,
  joins: Array<{ id: string; left_table_id: string; right_table_id: string }>,
): string | null {
  if (type === "source") {
    const tbl = tables.find((x) => x.id === id);
    return tbl ? tableLabel(t, tbl) : null;
  }
  if (type === "join") {
    const j = joins.find((x) => x.id === id);
    if (!j) return null;
    const left = tables.find((x) => x.id === j.left_table_id);
    const right = tables.find((x) => x.id === j.right_table_id);
    const fallback = t("modelBuilder.unknown");
    return `${left ? tableLabel(t, left) : fallback} \u2194 ${right ? tableLabel(t, right) : fallback}`;
  }
  return null;
}

// The toolbar actions moved to the header folder; re-exported for callers
// (and tests) that import them from this page.
export { ModelToolbarActions } from "../components/Builder/header/ModelToolbarActions";
