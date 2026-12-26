import { useState, useCallback, useEffect, useRef, useMemo } from 'react';
import {
  ThemeProvider, CssBaseline, Box, Typography,
  CircularProgress, Alert, Button,
} from '@mui/material';
import { QueryClient, QueryClientProvider, useQueryClient, useQuery } from '@tanstack/react-query';
import { theme, tokens } from './theme';
import { useAuth } from './hooks/useAuth';
import type { LoginFormData } from './hooks/useAuth';
import { useExcel, type InsertMetadata } from './hooks/useExcel';
import { usePersonaFiltered } from './hooks/usePersona';
import { ToastProvider, ToastViewport, useToast } from './components/Toast/ToastProvider';
import { ConfirmProvider, useConfirm } from './components/Confirm/ConfirmProvider';
import { healthCheck } from './api/gateway';
import { setLastMode, getLastMode, getCfHeartbeat, isCfHeartbeatCurrent } from './utils/storage';
import { getAgentConfig } from './api/agentService';
import { getOwnWorkbookScope, useWorkbookContextTransition } from './hooks/useWorkbookContextTransition';
import { getProjects, getModels, getMeasures } from './api/modelService';
import { useGlossary, useFactGroups, useModel } from './hooks/useModel';
import { ApiError, formatApiError } from './api/client';
import { getCurrentUser } from './api/auth';
import { useConversationStore, type TurnResponse, type ConversationState, type AgentConfig, type ResultMeta } from '@tessallite/shared-ui';
import { createExcelAdapter } from './api/agentChatAdapter';
import { chatT } from './i18n/chatStrings';
import LoginScreen from './components/LoginScreen/LoginScreen';
import ExcelChatShell from './components/AskTessallite/ExcelChatShell';
import ReportBuilder from './components/ReportBuilder/ReportBuilder';
import { KpiPanel } from './components/KpiPanel';
import GlossaryModal from './components/Glossary/GlossaryModal';
import { AppHeader, ModeTabs, OfflineBanner, FunctionsUnboundBanner, AppFooter } from './components/Shell';
import type { AppMode } from './components/Shell';
import DrillPanel from './components/DrillThrough/DrillPanel';
import DiagnosticsPanel from './components/Settings/DiagnosticsPanel';
import { strings, templates } from './i18n/strings';
import { buildDrillRequestContext, resolveCellContext, type MeasureLookup } from './utils/cellContext';
import { TESSALLITE_CONNECTION_NAME } from './utils/excelFormulas';
import { checkNativeConnection, paneNativeConnection, readNativeConnection } from './utils/nativeConnection';
import type { Measure, Persona, WorkingScope } from './types/tessallite';
import { checkResultLocalPivotFields } from './utils/zoneQuery';
import { answerCurrency, ChartSeriesLimitError } from './utils/excelCharts';
import { buildTableDrillMetadata } from './utils/drillMetadata';
import { describeChartInsertResult, describeTableInsertResult } from './utils/measureFormulaInsert';
import { executeQuery } from './api/queryRouter';
import { normalizeAgentSemanticQuery } from './utils/semanticQueryNormalizer';
import {
  buildExtractionQuery,
  canInsertLocalPivot,
  resultMetaFromExtraction,
  resultNeedsRefetch,
} from './utils/resultCompleteness';
import { tableResultStatus } from './utils/reportBuilderActions';
import { resolveAgentChartPlan, resolveFullResult as resolveResultForInsert } from './utils/resolveFullResult';
import type { WorksheetValue } from './utils/dataTypes';
import { logError } from './utils/diagnostics';
import { createContextTransitionCoordinator } from './utils/contextTransition';
import {
  FORMULA_ATTEMPT_EVENT,
  FORMULA_BINDING_PROBE_POLL_MS,
  FORMULA_BINDING_PROBE_TIMEOUT_MS,
  writtenCellsShowUnboundFunctions,
  type FormulaAttemptDetail,
} from './utils/formulaBindingProbe';
// TEST PROFILE build only. Constant `false` / identity helpers in every
// ordinary build, so nothing below changes shipping behaviour.
import { preferredProject, preferredModel } from './testProfile';

export type { AppMode };

function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: 2, staleTime: 30000 } },
  });
}

interface AgentConfigState {
  configured: boolean;
  displayName?: string;
  // Bug-6360: keep the full server AgentConfig so downstream chat features that
  // read arbitrary config fields (feedback_enabled, output format, chart
  // settings, disclosure text, ...) actually receive them. Previously only four
  // fields were copied into state, so `config.feedback_enabled` was always
  // undefined and chat feedback was permanently disabled in Excel.
  config: AgentConfig | null;
}

function AppInner({ auth }: { auth: ReturnType<typeof useAuth> }) {
  const queryCache = useQueryClient();
  const { authState, renewal, profiles, activeProfile, login, logout, switchProfile, deleteProfile } = auth;
  const { showToast, resolveToast } = useToast();
  const handleBusy = useCallback(() => showToast(strings.toasts.excelBusy, 'info'), [showToast]);

  const startNewConversation = useConversationStore((s: ConversationState) => s.startNewConversation);
  const resetSession = useConversationStore((s: ConversationState) => s.resetSession);
  const setPendingPersonaId = useConversationStore((s: ConversationState) => s.setPendingPersonaId);
  const modelIdRef = useRef<string | null>(null);
  const initialContextAttemptRef = useRef(false);
  const [initialContextRetry, setInitialContextRetry] = useState(0);
  const contextTransitionsRef = useRef<ReturnType<typeof createContextTransitionCoordinator> | null>(null);
  if (!contextTransitionsRef.current) {
    contextTransitionsRef.current = createContextTransitionCoordinator();
  }
  const contextTransitions = contextTransitionsRef.current;

  const healthPollsRef = useRef<ReturnType<typeof createContextTransitionCoordinator> | null>(null);
  if (!healthPollsRef.current) {
    healthPollsRef.current = createContextTransitionCoordinator();
  }
  const healthPolls = healthPollsRef.current;
  // Bug-5965: refs to the tab elements so keyboard navigation can move focus
  // (roving tabindex) as the user arrows across the tab strip.

  const [mode, setMode] = useState<AppMode>('report-builder');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [loginLoading, setLoginLoading] = useState(false);
  const [connected, setConnected] = useState(false);
  const [offlineBanner, setOfflineBanner] = useState(false);
  const [functionsUnbound, setFunctionsUnbound] = useState(false);

  const [projectId, setProjectId] = useState<string | null>(null);
  const [modelId, setModelId] = useState<string | null>(null);
  modelIdRef.current = modelId;
  // R3 (alert-mechanism audit, 2026-08-25): a styled confirm dialog instead
  // of useExcel's native window.confirm() fallback, matching every other
  // "are you sure?" in the app.
  const confirm = useConfirm();
  // F-025-16 / Bug-6363: pass the active modelId so scorecard/entity inserts
  // scope their manifest entries to this model (no cross-model "Deleted from
  // source" false positives). Declared here because useExcel needs modelId.
  const { insertTable: excelInsertTable, insertChart: excelInsertChart, insertAgentChart: excelInsertAgentChart, insertLocalPivot: excelInsertLocalPivot, insertKpiScorecard: excelInsertKpiScorecard, readCellValue } = useExcel(confirm, handleBusy, modelId || undefined);
  const excelAdapter = useMemo(
    () => createExcelAdapter(() => modelIdRef.current),
    [],
  );
  const [projectsLoading, setProjectsLoading] = useState(false);
  const [projectsError, setProjectsError] = useState<string | null>(null);
  const [projectsList, setProjectsList] = useState<{ id: string; name: string; slug?: string }[]>([]);
  const [modelsList, setModelsList] = useState<{ id: string; name: string; slug?: string; display_currency?: string }[]>([]);

  const [agentConfig, setAgentConfig] = useState<AgentConfigState>({ configured: false, config: null });

  const [glossaryOpen, setGlossaryOpen] = useState(false);

  const [activePersonaId, setActivePersonaId] = useState<string | null>(null);
  const [activeFactGroupId, setActiveFactGroupId] = useState<string | null>(null);
  const principal = useQuery({ queryKey: ['currentPrincipal', activeProfile?.id, authState], queryFn: getCurrentUser,
    enabled: authState === 'authenticated', retry: false });
  const principalKey = principal.data ? `${activeProfile?.id}:${principal.data.id}` : null;
  const servedModel = useModel(projectId, modelId, {principalKey}, activePersonaId);
  const factGroups = useFactGroups(projectId, modelId, principalKey, activePersonaId, servedModel.data?.deployed_version_id);
  const workingScope = useMemo<WorkingScope>(() => ({factGroupId: activeFactGroupId,
    principalKey, deployedVersionId: servedModel.data?.deployed_version_id ?? null}),
    [activeFactGroupId, principalKey, servedModel.data?.deployed_version_id]);
  const scopeReady = !!principalKey && !principal.isError && !!workingScope.deployedVersionId && !servedModel.isError
    && !factGroups.isLoading && !factGroups.isError
    && (!activeFactGroupId || factGroups.data?.some(group => group.id === activeFactGroupId));
  const workingKey = JSON.stringify([projectId, modelId, activePersonaId, workingScope]);
  const workingKeyRef = useRef(workingKey);
  workingKeyRef.current = workingKey;
  const { readiness: contextReadiness, apply: applyContextTransition, markPending } = useWorkbookContextTransition(scope => {
    if (!scope || scope.profileId !== (activeProfile?.id ?? null)) {
      setProjectId(null);
      setModelId(null);
      setActivePersonaId(null);
    setActiveFactGroupId(null);
      setPendingPersonaId(null);
      return false;
    }
    setProjectId(scope?.projectId ?? null);
    setModelId(scope?.modelId ?? null);
    setActivePersonaId(scope?.personaId ?? null);
    setActiveFactGroupId(scope?.factGroupId ?? null);
    setPendingPersonaId(scope?.personaId ?? null);
    return true;
  }, authState === 'authenticated' ? activeProfile : null, renewal);
  const personaData = usePersonaFiltered(projectId, modelId, activePersonaId, workingScope);
  const scopeNames = useMemo(
    () => Object.fromEntries([...modelsList, ...personaData.personas].map(item => [item.id, item.name])),
    [modelsList, personaData.personas],
  );
  const { data: glossaryEntries } = useGlossary(projectId, modelId, activePersonaId, workingScope, scopeReady);

  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);

  const [drillOpen, setDrillOpen] = useState(false);
  const [drillMeasureId, setDrillMeasureId] = useState('');
  const [drillMeasureName, setDrillMeasureName] = useState('');
  const [drill, setDrill] = useState<{
    context: Record<string, unknown>; projectId?: string; modelId?: string;
  }>({ context: {} });
  const [drillContextKey, setDrillContextKey] = useState<string | null>(null);

  const handleProjectChange = useCallback((newProjectId: string) => {
    const transition = contextTransitions.begin();
    if (!transition.isCurrent()) return;

    // Commit the visible scope immediately under this generation. All later
    // async continuations must pass the same guard before touching state.
    setProjectId(newProjectId);
    setModelId(null);
    setModelsList([]);
    setProjectsError(null);
    startNewConversation();
    setActivePersonaId(null);
      setActiveFactGroupId(null);
    markPending({ profileId: activeProfile?.id ?? null, projectId: newProjectId, modelId: null, personaId: null });

    void contextTransitions.run(transition, async (current) => {
      if (!current.isCurrent()) return;
      let models: Awaited<ReturnType<typeof getModels>>;
      try {
        models = await getModels(newProjectId, current.signal);
      } catch (error) {
        if (!current.isCurrent()) return;
        // Bug-6370: a failed model fetch on project change was silently
        // swallowed, leaving the panes empty. Surface it so the user knows to
        // retry, while an obsolete fetch remains completely silent.
        setProjectsError(strings.projects.loadFailed);
        showToast(strings.projects.loadFailed, 'error');
        // Also reconcile when fetching the requested project failed before
        // any write. A failure must not leave the optimistic selection active.
        await applyContextTransition({
          generation: current.generation,
          isCurrent: current.isCurrent,
          persist: async () => { throw error; },
        });
        return;
      }
      if (!current.isCurrent()) return;
      setModelsList(models);
      const firstModel = models[0];
      if (firstModel) {
        setModelId(firstModel.id);
      } else {
        // Bug-6370: an empty model list is a real, user-visible state — record
        // it rather than leaving the panes blank with no explanation.
        setProjectsError(strings.projects.noModels);
      }
      await applyContextTransition({
        generation: current.generation,
        isCurrent: current.isCurrent,
        update: own => ({
          ...own,
          modelContext: firstModel ? { projectId: newProjectId, modelId: firstModel.id,
            modelSlug: firstModel.slug, modelName: firstModel.name } : null,
          personaId: null, factGroupId: null, deployedVersionId: null,
        }),
      });
    }).catch(() => { /* The persistent readiness notice owns this failure. */ });
  }, [contextTransitions, startNewConversation, showToast, applyContextTransition, markPending, activeProfile?.id]);

  const handleModelChange = useCallback((newModelId: string) => {
    const transition = contextTransitions.begin();
    if (!transition.isCurrent()) return;
    setModelId(newModelId);
    startNewConversation();
    setActivePersonaId(null);
      setActiveFactGroupId(null);
    markPending({ profileId: activeProfile?.id ?? null, projectId, modelId: newModelId, personaId: null });

    // F-025-03 / Bug-9826: persist, invalidate, and recalculate are one queued
    // lifecycle. A newer generation aborts this transition and prevents its
    // continuations from publishing stale state or storage.
    void contextTransitions.run(transition, async (current) => {
      const selectedModel = modelsList.find(m => m.id === newModelId);
      await applyContextTransition({
        generation: current.generation,
        isCurrent: current.isCurrent,
        update: own => ({
          ...own,
          modelContext: projectId
            ? { projectId, modelId: newModelId, modelSlug: selectedModel?.slug, modelName: selectedModel?.name }
            : own.modelContext,
          personaId: null, factGroupId: null, deployedVersionId: null,
        }),
      });
    }).catch(() => { /* The persistent readiness notice owns this failure. */ });
  }, [contextTransitions, startNewConversation, projectId, modelsList, applyContextTransition, markPending, activeProfile?.id]);

  const handleLogin = useCallback(async (data: LoginFormData, remember: boolean) => {
    setLoginLoading(true);
    setLoginError(null);
    try {
      await login(data, remember);
    } catch (e) {
      setLoginError(e instanceof ApiError && e.status !== 401 ? formatApiError(e) : strings.auth.loginFailed);
    } finally {
      setLoginLoading(false);
    }
  }, [login]);

  const handleModeChange = useCallback((newMode: AppMode) => {
    setMode(newMode);
    setLastMode(newMode);
  }, []);


  // The authenticated tree is discarded on every termination, including
  // expiry and API refusal. Cancel work and clear stores outside React too.
  const clearSessionState = useCallback(() => {
    healthPolls.cancel();
    contextTransitions.cancel();
    resetSession();
    void queryCache.cancelQueries();
    queryCache.clear();
  }, [contextTransitions, healthPolls, resetSession, queryCache]);
  useEffect(() => {
    if (authState === 'authenticated') return clearSessionState;
  }, [authState, clearSessionState]);

  const handleRemoveProfile = useCallback(async (profileId: string) => {
    await deleteProfile(profileId);
    showToast(strings.app.profileRemoved, 'info');
  }, [deleteProfile, showToast]);

  // F-025-24: a single health-poll routine, shared by the 30 s interval and the
  // offline-banner Retry button. The persistent banner is the sole owner of
  // the active outage state; transient toasts remain available for recovery
  // and unrelated operation outcomes without duplicating the outage message.
  const wasConnectedRef = useRef(true);
  const runHealthPoll = useCallback(async () => {
    const poll = healthPolls.begin();
    try {
      await healthCheck();
      if (!poll.isCurrent()) return;
      if (!wasConnectedRef.current) {
        showToast(strings.connection.restored, 'success');
      }
      setConnected(true);
      setOfflineBanner(false);
      wasConnectedRef.current = true;
    } catch {
      if (!poll.isCurrent()) return;
      setConnected(false);
      wasConnectedRef.current = false;
      setOfflineBanner(true);
    }
  }, [healthPolls, showToast]);

  useEffect(() => {
    if (authState !== 'authenticated') return;
    wasConnectedRef.current = true;
    runHealthPoll();
    const interval = setInterval(runHealthPoll, 30000);
    return () => {
      clearInterval(interval);
      healthPolls.cancel();
    };
  }, [authState, healthPolls, runHealthPoll]);

  // Bug-10155: detect a genuine custom-functions binding failure only after a
  // user-initiated formula write. Before the first formula there is no
  // post-context acknowledgement to read, so login remains neutral rather
  // than presenting a false re-insertion warning.
  // Reopened 2026-09-29: a missing acknowledgement alone is NOT evidence of
  // unbinding. The runtime acknowledges only after a successful context read,
  // so a cold (lazy) runtime start, a slow storage bridge, or a cell that
  // executed and returned a context error all missed the 5 s window and raised
  // a false "re-insert the add-in" banner. The warning now needs proof: the
  // cells this attempt wrote read #NAME? (Excel could not resolve the function).
  useEffect(() => {
    if (authState !== 'authenticated') {
      setFunctionsUnbound(false);
      return;
    }

    let pollId: ReturnType<typeof setInterval> | null = null;
    let timeoutId: ReturnType<typeof setTimeout> | null = null;

    const stopProbe = () => {
      if (pollId !== null) clearInterval(pollId);
      if (timeoutId !== null) clearTimeout(timeoutId);
      pollId = null;
      timeoutId = null;
    };

    const beginProbe = (event: Event) => {
      const written = (event as CustomEvent<FormulaAttemptDetail | undefined>).detail;
      const probeStartedAt = Date.now();
      stopProbe();
      // A new formula attempt gets a fresh opportunity to acknowledge. This
      // also clears a warning from an earlier failed attempt immediately.
      setFunctionsUnbound(false);

      const acknowledged = (): boolean => {
        if (!isCfHeartbeatCurrent(getCfHeartbeat(), probeStartedAt)) return false;
        stopProbe();
        return true;
      };

      pollId = setInterval(acknowledged, FORMULA_BINDING_PROBE_POLL_MS);
      timeoutId = setTimeout(() => {
        if (acknowledged()) return;
        stopProbe();
        setFunctionsUnbound(writtenCellsShowUnboundFunctions(written));
      }, FORMULA_BINDING_PROBE_TIMEOUT_MS);
    };

    window.addEventListener(FORMULA_ATTEMPT_EVENT, beginProbe);
    return () => {
      stopProbe();
      window.removeEventListener(FORMULA_ATTEMPT_EVENT, beginProbe);
      setFunctionsUnbound(false);
    };
  }, [authState]);

  // F-025-24: Retry polls immediately so the banner clears the moment
  // connectivity is back, not on the next 30 s tick.
  const handleRetryConnection = useCallback(() => {
    runHealthPoll();
  }, [runHealthPoll]);

  // F-025-24: the stored last-mode is the seed value; the `?mode=` ribbon
  // deep-link, if present, must win. Resolve the async stored mode first and
  // only apply it when no URL mode param is supplied, so a deep-link can never
  // be overwritten by a late-resolving storage read. `kpi` is now an accepted
  // URL mode value too (it is a valid stored/selectable mode).
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const modeParam = params.get('mode');
    if (modeParam === 'ask' || modeParam === 'report-builder' || modeParam === 'kpi') {
      setMode(modeParam);
      return;
    }
    getLastMode().then((m: string | null) => {
      if (m === 'ask' || m === 'report-builder' || m === 'kpi') setMode(m);
    });
  }, []);

  useEffect(() => {
    if (authState !== 'authenticated') {
      initialContextAttemptRef.current = false;
      return;
    }
    if (initialContextAttemptRef.current) return;
    initialContextAttemptRef.current = true;

    const transition = contextTransitions.begin();
    if (!transition.isCurrent()) return;
    setProjectsLoading(true);
    setProjectsError(null);

    void contextTransitions.run(transition, async (current) => {
      let restore: Awaited<ReturnType<typeof getOwnWorkbookScope>>;
      let projects: Awaited<ReturnType<typeof getProjects>>;
      try {
        // A workbook reopens on its own scope; the shared context holds the
        // scope of whichever workbook was used last.
        restore = await getOwnWorkbookScope(activeProfile);
        if (!current.isCurrent()) return;
        projects = await getProjects(current.signal);
      } catch (e) {
        if (!current.isCurrent()) return;
        setProjectsError(e instanceof ApiError ? formatApiError(e) : strings.projects.loadFailed);
        return;
      }
      if (!current.isCurrent()) return;
      setProjectsList(projects);
      if (projects.length === 0) {
        setProjectsError(strings.projects.none);
        return;
      }
      // Outside a test build this is `projects[0]`, unchanged.
      const pid = projects.find(p => p.id === restore?.modelContext?.projectId)?.id
        ?? preferredProject(projects, projects[0]).id;
      let models: { id: string; name: string; slug?: string; display_currency?: string }[] = [];
      try {
        models = await getModels(pid, current.signal);
      } catch {
        // Models are optional for the initial project render; retain the
        // existing behaviour of showing the project while exposing the empty
        // model state below.
      }
      if (!current.isCurrent()) return;
      setModelsList(models);
      setProjectId(pid);
      if (models.length === 0) {
        setProjectsError(strings.projects.noModels);
        await applyContextTransition({
          generation: current.generation,
          isCurrent: current.isCurrent,
          update: own => ({ ...own, modelContext: null, personaId: null, factGroupId: null, deployedVersionId: null }),
        });
        return;
      }
      // Outside a test build this is `models[0]`, unchanged.
      const firstModel = models.find(m =>
        pid === restore?.modelContext?.projectId && m.id === restore?.modelContext?.modelId)
        ?? preferredModel(models, models[0]);
      const sameModel = firstModel.id === restore?.modelContext?.modelId && pid === restore?.modelContext?.projectId;
      setModelId(firstModel.id);
      await applyContextTransition({
        generation: current.generation,
        isCurrent: current.isCurrent,
        update: own => ({
          ...own,
          modelContext: { projectId: pid, modelId: firstModel.id,
            modelSlug: firstModel.slug, modelName: firstModel.name },
          personaId: sameModel ? restore?.personaId ?? null : null,
          factGroupId: sameModel ? restore?.factGroupId ?? null : null,
          deployedVersionId: sameModel ? restore?.deployedVersionId ?? null : null,
        }),
      });
    }).catch(() => { /* The persistent readiness notice owns a scope or recalculation failure. */ }).finally(() => {
      // Bug-11144: the first load is over however it ended, including when a
      // later selection superseded it. The indicator belongs to this load
      // alone, so it is cleared here and nowhere else in it.
      setProjectsLoading(false);
    });
  }, [authState, activeProfile?.id, initialContextRetry, contextTransitions, applyContextTransition]);

  useEffect(() => {
    if (!projectId) {
      setAgentConfig({ configured: false, config: null });
      return;
    }
    let cancelled = false;
    const controller = new AbortController();

    getAgentConfig(projectId, controller.signal)
      .then(config => {
        if (cancelled) return;
        setAgentConfig({
          // Bug-12201: the agent config response carries `enabled`; it has no
          // `configured`, `provider` or `model` field.
          configured: config.enabled ?? false,
          displayName: config.display_name,
          // Bug-6360: retain the entire server config object. getAgentConfig's
          // generic return type is a thin view, but the runtime payload carries
          // every AgentConfig field (feedback_enabled et al.); keep it intact
          // for the chat surface.
          config: config as unknown as AgentConfig,
        });
      })
      .catch(() => {
        if (cancelled) return;
        setAgentConfig({ configured: false, config: null });
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [projectId]);

  // Bug-6357 / Bug-10171: resolve a worksheet extraction independently from
  // the chat preview. The agent-service caps `query_result_sample` at 50 rows,
  // so inserts re-execute via `/api/v1/plugin/execute` when the preview omits
  // rows, the result contract reports that a system cap made it partial, or a
  // fact group or per-model choice is selected (Bug-11139).
  // R1 review fix: when a larger extraction is needed but re-fetch is impossible
  // (missing semantic_query / projectId / modelId) or fails (network/auth),
  // warn the user via toast and return a blocked status to BLOCK the insert
  // rather than silently inserting the partial 50-row sample.
  // Bug-6357-A: returns a discriminated result so insert handlers can
  // distinguish "blocked (toast already shown)" from "genuinely empty
  // (no data at all)" and show exactly ONE correct toast per case.
  // Bug-6357-B: when re-fetch succeeds but returns empty rows for a
  // truncated result, block the insert instead of falling back to the
  // partial 50-row sample.
  const resolveFullResult = useCallback((turn: TurnResponse, includeChartMembers?: boolean) =>
    resolveResultForInsert(turn, { projectId, modelId, activePersonaId, scope: workingScope,
      isCurrent: () => workingKeyRef.current === workingKey, includeChartMembers }, showToast),
  [projectId, modelId, activePersonaId, workingScope, workingKey, showToast]);

  const handleInsertTable = useCallback(async (turn: TurnResponse) => {
    const resolved = await resolveFullResult(turn);
    if (workingKeyRef.current !== workingKey) return;
    if (resolved.status === 'blocked') return;
    if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataToInsert, 'info');
      return;
    }
    const { headers, rows, resultMeta, wasRefetched, annotation, columnTypes, drillCoordinates } = resolved;
    // Use the fields and roles associated with these exact result columns.
    // Agent headers are technical keys, which may match another field's caption.
    const drill = buildTableDrillMetadata(annotation, drillCoordinates.columns, headers);
    const measureColumns = Object.keys(drill.measureColumns).length > 0 ? drill.measureColumns : undefined;
    const dimensionColumns = Object.keys(drill.dimensionColumns).length > 0 ? drill.dimensionColumns : undefined;
    try {
      const tableResult = await excelInsertTable(
        headers,
        rows,
        // Bug-6915: anchor at the user's active cell (with overwrite confirm),
        // not A1. insertTable owns the OVERWRITE_WARNING confirm-and-retry.
        { useActiveCell: true },
        {
          projectId: projectId || undefined,
          modelId: modelId || undefined,
          ...resolved.drillScope,
          // Bug-6366: pass human-readable model and persona labels so the
          // inserted table's provenance footer reads "Model: Sales | Viewing as:
          // Analyst" instead of raw UUIDs (the footer falls back to ids only
          // when no label is supplied).
          modelLabel: modelsList.find(m => m.id === modelId)?.name,
          personaLabel: scopeNames[resolved.drillScope.personaId ?? ''],
          conversationId: turn.conversation_id || undefined,
          turnId: turn.id || undefined,
          semanticQuery: turn.id
            ? JSON.stringify({ source: 'agent', conversation_id: turn.conversation_id, message_id: turn.id })
            : undefined,
          columnHeaders: headers,
          columnTypes,
          measureColumns,
          dimensionColumns,
          drillCoordinates,
          formatTokens: drill.formatTokens,
          numberFormats: drill.numberFormats,
          currency: answerCurrency(turn.result_meta),
          ...tableResultStatus(resultMeta, rows.length),
        },
      );
      // Bug-6737: outcome-derived toast -- same pattern as chart inserts.
      const toastCall = describeTableInsertResult(tableResult.address !== null, rows.length, tableResult.postStepWarning, tableResult.blocked, wasRefetched && resultMeta?.completeness === 'complete');
      if (toastCall) showToast(toastCall.message, toastCall.severity);
    } catch {
      showToast(strings.toasts.insertTableFailed, 'error');
    }
  }, [resolveFullResult, excelInsertTable, showToast, projectId, modelId, modelsList, scopeNames, workingKey]);

  const handleFeedback = useCallback(async (turnId: string, vote: 'up' | 'down') => {
    if (!projectId) return;
    const convId = useConversationStore.getState().activeConversationId;
    if (!convId) return;
    try {
      await excelAdapter.submitFeedback(projectId, convId, turnId, vote);
      showToast(strings.toasts.feedbackRecorded, 'success');
    } catch {
      showToast(strings.toasts.feedbackFailed, 'error');
    }
  }, [projectId, excelAdapter, showToast]);

  // Bug-6733: chart insert toast is decided from the actual insert outcome.
  // The chart is the agent's own decision: type, column roles and shaped rows
  // come from the turn's visual artifact (the same payload the pane renders),
  // so the sheet chart and the pane chart cannot disagree. Nothing is detected
  // or recommended on this side (Bug-10062 follow-up, 2026-09-16).
  const handleInsertChart = useCallback(async (turn: TurnResponse) => {
    try {
      const plan = await resolveAgentChartPlan(turn, resolveFullResult, showToast);
      if (!plan || workingKeyRef.current !== workingKey) return;
      const chartResult = await excelInsertAgentChart(plan);
      const toastCall = describeChartInsertResult(chartResult.address !== null, chartResult.postStepWarning);
      if (toastCall) showToast(toastCall.message, toastCall.severity);
    } catch (error) {
      if (error instanceof ChartSeriesLimitError) {
        showToast(templates.toasts.chartSeriesLimit(error.seriesCount, error.maxSeries), 'warning');
        return;
      }
      showToast(strings.toasts.chartInsertFailed, 'error');
    }
  }, [excelInsertAgentChart, showToast, resolveFullResult, workingKey]);

  const handleInsertLocalPivot = useCallback(async (turn: TurnResponse) => {
    // Bug-6357: resolve the full result set instead of the 50-row sample.
    // Bug-6357-A: only show "no data" for genuinely empty results; when
    // blocked (truncation warning already shown), do NOT add a second toast.
    const resolved = await resolveFullResult(turn);
    if (workingKeyRef.current !== workingKey) return;
    if (resolved.status === 'blocked') return;
    if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataForPivot, 'info');
      return;
    }
    const { headers, rows, resultMeta, annotation, drillCoordinates } = resolved;
    if (!canInsertLocalPivot(resultMeta)) {
      showToast(strings.toasts.resultCompletenessRequired, 'warning');
      return;
    }
    // Bug-10388: a complete result is not proof that Excel may SUM it. Every
    // value field must be a measure the model service marks as additive.
    const { columns } = drillCoordinates;
    if (columns.some(column => !column.role)) {
      showToast(strings.toasts.pivotRolesRequired, 'warning');
      return;
    }
    const dataFields = columns.filter(column => column.role === 'measure').map(column => column.key);
    const rowFields = columns.filter(column => column.role === 'dimension').map(column => column.key);
    if (dataFields.length > 0) {
      let catalogue: Measure[] = [];
      if (projectId && modelId) {
        try {
          catalogue = await getMeasures(projectId, modelId, activePersonaId || undefined, workingScope);
          if (workingKeyRef.current !== workingKey) return;
        } catch {
          // Bug-10593: a failed catalogue load is not evidence that every
          // measure is non-additive. Still refuse (fail closed), but say the
          // check could not run and to try again.
          showToast(strings.toasts.localPivotCatalogueUnavailable, 'warning');
          return;
        }
      }
      const { nonAdditive, unconfirmed } = checkResultLocalPivotFields(dataFields, turn.citations, catalogue);
      const titles = (names: string[]) => names.map(name => annotation?.measures?.[name]?.title || name);
      if (nonAdditive.length > 0) {
        showToast(templates.toasts.localPivotUnsafeMeasures(titles(nonAdditive)), 'warning');
        return;
      }
      if (unconfirmed.length > 0) {
        showToast(templates.toasts.localPivotUnconfirmedMeasures(titles(unconfirmed)), 'warning');
        return;
      }
    }
    try {
      const { formatTokens, numberFormats } = buildTableDrillMetadata(annotation, columns, headers);
      await excelInsertLocalPivot(headers, rows, {
        rowFields, dataFields, columnFields: [], filterFields: [],
      }, annotation, resolved.columnTypes, drillCoordinates, {
        formatTokens, numberFormats, currency: answerCurrency(turn.result_meta),
      });
      showToast(strings.toasts.pivotCreated, 'success');
    } catch (e) {
      // The cause goes to the Diagnostics panel; the toast stays generic.
      logError(`PivotTable insertion failed: ${e instanceof Error ? e.message : String(e)}`);
      showToast(strings.toasts.pivotInsertFailed, 'error');
    }
  }, [resolveFullResult, excelInsertLocalPivot, showToast, projectId, modelId, activePersonaId, workingScope, workingKey]);

  const handleOpenDrill = useCallback(async () => {
    try {
      const cell = await readCellValue();
      if (workingKeyRef.current !== workingKey) return;
      // Build measure lookup if project/model are available
      let measureLookup: MeasureLookup | undefined;
      if (projectId && modelId) {
        try {
          const measures = await getMeasures(projectId, modelId, activePersonaId || undefined, workingScope);
          if (workingKeyRef.current !== workingKey) return;
          const byName = new Map<string, string>();
          const byDisplayName = new Map<string, string>();
          for (const m of measures) {
            byName.set(m.name, m.id);
            byDisplayName.set(m.display_name, m.id);
          }
          measureLookup = { byName, byDisplayName };
        } catch {
          // proceed without measure lookup
        }
      }
      const ctx = await resolveCellContext(cell.address, cell.value, cell.formula, measureLookup);
      if (workingKeyRef.current !== workingKey) return;
      // Bug-10306: a reason is checked BEFORE "unknown": a failed metadata read
      // resolves to an unknown cell WITH a reason, and must say "try again".
      if (ctx.unavailableReason) {
        // Bug-10302: map every known reason CODE to its explanation. An
        // unmapped value falls back to itself so a new producer code is still
        // visible rather than silently swallowed.
        const reasonMessages: Record<string, string> = {
          cube_filter_context_unrecoverable: strings.toasts.cubeDrillContextUnavailable,
          cube_connection_not_tessallite: strings.toasts.cubeDrillConnectionNotTessallite,
          drill_extract: strings.drill.snapshot,
          pivoted_cross_tab: strings.toasts.drillCrossTabUnavailable,
          drill_population_unavailable: strings.toasts.drillPopulationUnavailable,
          metadata_unavailable: strings.toasts.drillMetadataUnavailable,
          drill_coordinate_unavailable: strings.toasts.drillCoordinateUnavailable,
          legacy_record_unproven: strings.toasts.drillLegacyRecordUnproven,
        };
        showToast(reasonMessages[ctx.unavailableReason] ?? ctx.unavailableReason, 'error');
        return;
      }
      if (ctx.type === 'unknown') {
        showToast(strings.toasts.selectCellForDrill, 'info');
        return;
      }
      // The selected CUBE formula names the workbook's "Tessallite"
      // connection (cellContext refuses any other). Its detail is asked for in
      // the pane's selection, so the drill goes ahead only when the workbook
      // records that connection for the same selection; otherwise the rows
      // would belong to another scope.
      if (ctx.type === 'cube-formula') {
        const check = checkNativeConnection(readNativeConnection(), paneNativeConnection({
          serverUrl: activeProfile?.serverUrl || '', tenantSlug: activeProfile?.tenantId || '',
          projectSlug: projectsList.find(p => p.id === projectId)?.slug || '',
          modelSlug: modelsList.find(m => m.id === modelId)?.slug || '',
          personaSlug: personaData.activePersona?.slug || null,
          modelId: modelId || '', personaId: activePersonaId, scope: workingScope,
        }).target);
        if (check.kind !== 'matches') {
          showToast(check.kind === 'not_recorded'
            ? strings.toasts.cubeDrillConnectionNotRecorded
            : templates.toasts.cubeDrillConnectionOtherScope(check.recorded.endpoint, check.recorded.catalog), 'error');
          return;
        }
      }
      if (!ctx.measureId) {
        showToast(strings.toasts.drillMeasureUnavailable, 'error');
        return;
      }
      if (ctx.type === 'plugin-table' && (!ctx.deployedVersionId?.trim() || !ctx.modelId || !ctx.projectId)) {
        showToast(strings.toasts.drillDeploymentUnknown, 'error');
        return;
      }
      setDrillMeasureId(ctx.measureId || '');
      setDrillMeasureName(ctx.measureName || strings.app.selectedValue);
      // F-025-06/F-025-04: build the request in the backend's
      // DrillThroughRequest shape. Inserted-table row coordinates go in
      // grouping_levels; CUBEVALUE slicer/member coordinates go in filters so
      // they constrain the leaf result without triggering hierarchy step-down.
      // A table can outlive the pane selection. Attribute its measure to
      // the stored model, keeping worksheet metadata out of the API payload.
      setDrill({
        projectId: ctx.projectId || projectId || undefined,
        modelId: ctx.modelId || modelId || undefined,
        context: buildDrillRequestContext(ctx, activePersonaId, workingScope.deployedVersionId, activeFactGroupId),
      });
      setDrillContextKey(workingKey);
      setDrillOpen(true);
    } catch {
      showToast(strings.toasts.cellContextFailed, 'error');
    }
  }, [readCellValue, projectId, modelId, activePersonaId, activeFactGroupId, workingScope, workingKey,
    activeProfile, projectsList, modelsList, personaData.activePersona]);

  const handleDrillInsertSheet = useCallback(async (
    headers: string[], rows: WorksheetValue[][], metadata: InsertMetadata,
  ) => {
    try {
      const result = await excelInsertTable(headers, rows, { useActiveCell: true }, metadata);
      const toast = describeTableInsertResult(result.address !== null, rows.length, result.postStepWarning, result.blocked);
      if (!toast) return;
      const partial = result.address && metadata.resultCompleteness === 'partial';
      showToast(partial ? `${toast.message} ${metadata.resultStatus}` : toast.message, partial ? 'warning' : toast.severity);
    } catch (e) {
      showToast(strings.toasts.insertDrillRowsFailed, 'error');
    }
  }, [excelInsertTable, showToast]);

  const handlePersonaSelect = useCallback((persona: Persona | null) => {
    const transition = contextTransitions.begin();
    if (!transition.isCurrent()) return;
    const newPersonaId = persona?.id || null;
    markPending({ profileId: activeProfile?.id ?? null, projectId, modelId, personaId: newPersonaId });
    setActivePersonaId(newPersonaId);
    // Bug-7735: synchronously update the zustand store so handleSend sees
    // the correct persona even before React's useEffect sync fires.
    setPendingPersonaId(newPersonaId);
    // F-025-03: a persona switch changes the governed scope. Persist the new
    // persona FIRST, then invalidate + recalc via the single awaited
    // transition, so no formula caches a value authorised for the OLD persona
    // under the new generation. The transition also requests a
    // full workbook rebuild so already-inserted cells recompute under the new
    // persona instead of retaining the previous persona's values for up to 60s.
    startNewConversation();
    void contextTransitions.run(transition, async (current) => {
      try {
        await applyContextTransition({
          generation: current.generation,
          isCurrent: current.isCurrent,
          update: own => ({ ...own, personaId: newPersonaId }),
        });
        if (current.isCurrent()) {
          if (persona) {
            showToast(templates.toasts.switchedPersona(persona.name), 'info');
          }
        }
      } catch {
        if (!current.isCurrent()) return;
        // The transition reconciles the actual persisted scope, including a
        // write that completed after supersession. Never restore UI alone.
        showToast(strings.connection.personaSwitchFailed, 'warning');
      }
    });
  }, [contextTransitions, showToast, startNewConversation, setPendingPersonaId, applyContextTransition, markPending, activeProfile?.id, projectId, modelId]);

  const handleGroupSelect = useCallback((groupId: string | null) => {
    if (factGroups.isError || factGroups.isLoading
      || (groupId && !factGroups.data?.some(group => group.id === groupId))) return;
    const transition = contextTransitions.begin();
    setActiveFactGroupId(groupId);
    markPending({profileId: activeProfile?.id ?? null, projectId, modelId,
      personaId: activePersonaId, factGroupId: groupId, deployedVersionId: workingScope.deployedVersionId});
    startNewConversation();
    setDrillOpen(false);
    void contextTransitions.run(transition, current => applyContextTransition({
      generation: current.generation, isCurrent: current.isCurrent,
      update: own => ({ ...own, factGroupId: groupId, deployedVersionId: workingScope.deployedVersionId ?? null }),
    })).catch(() => { /* Existing readiness reconciliation reports a failed transition. */ });
  }, [factGroups.data, factGroups.isError, factGroups.isLoading, contextTransitions,
    activeProfile?.id, projectId, modelId, activePersonaId, workingScope, markPending,
    startNewConversation, applyContextTransition]);

  useEffect(() => {
    const version = workingScope.deployedVersionId;
    if (projectsLoading || !version || contextReadiness.values !== 'submitted'
      || contextReadiness.committed?.modelId !== modelId
      || contextReadiness.committed?.deployedVersionId === version) return;
    const transition = contextTransitions.begin();
    void contextTransitions.run(transition, current => applyContextTransition({
      generation: current.generation, isCurrent: current.isCurrent,
      update: own => ({ ...own, deployedVersionId: version }),
    })).catch(() => { /* No automatic retry of a failed storage transition. */ });
  }, [projectsLoading, workingScope.deployedVersionId, modelId, contextReadiness.values,
    contextReadiness.committed, contextTransitions, applyContextTransition]);

  const askTabLabel = strings.app.ask;

  if (authState === 'loading') {
    return (
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <Box sx={{ width: '100vw', height: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
          <CircularProgress size={24} sx={{ color: tokens.colorPrimary }} />
        </Box>
      </ThemeProvider>
    );
  }

  if (authState === 'unauthenticated') {
    return (
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <Box sx={{ width: '100vw', height: '100vh', display: 'flex', flexDirection: 'column' }}>
          {auth.teardown ? (
            <Alert severity={auth.teardown.retry ? 'error' : 'info'}
              action={auth.teardown.retry && <Button onClick={auth.teardown.retry}>{strings.app.retry}</Button>}>
              {auth.teardown.retry ? strings.auth.cleanupFailed : strings.auth.signingOut}
            </Alert>
          ) : <LoginScreen
            key={activeProfile?.id}
            profile={activeProfile ?? profiles[0]}
            onLogin={handleLogin}
            loading={loginLoading}
            error={loginError}
          />}
        </Box>
      </ThemeProvider>
    );
  }

  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      {/* Bug-13217: no fixed minimum width -- Excel opens the pane narrower
          than 320 px, and a wider root clipped the field-list Add buttons. */}
      <Box sx={{ width: '100vw', height: '100vh', display: 'flex', flexDirection: 'column', overflow: 'hidden', bgcolor: tokens.colorWhite }}>
        <AppHeader
          profiles={profiles}
          activeProfile={activeProfile}
          projects={projectsList}
          projectId={projectId}
          models={modelsList}
          modelId={modelId}
          personas={personaData.personas}
          activePersonaId={activePersonaId}
          factGroups={factGroups.data} activeFactGroupId={activeFactGroupId}
          groupsLoading={factGroups.isLoading} groupsError={factGroups.isError}
          onGroupSelect={handleGroupSelect}
          onProjectChange={handleProjectChange}
          onModelChange={handleModelChange}
          onPersonaSelect={handlePersonaSelect}
          onOpenDrill={handleOpenDrill}
          onOpenGlossary={() => setGlossaryOpen(true)}
          onOpenDiagnostics={() => setDiagnosticsOpen(true)}
          onSwitchProfile={switchProfile}
          onRemoveProfile={handleRemoveProfile}
          onLogout={logout}
        />

        <ModeTabs mode={mode} onModeChange={handleModeChange} askLabel={askTabLabel} />

        {offlineBanner && <OfflineBanner onRetry={handleRetryConnection} />}
        {!offlineBanner && functionsUnbound && <FunctionsUnboundBanner />}
        <ToastViewport />
        {contextReadiness.values !== 'submitted' && (
          <Alert severity={contextReadiness.values === 'pending' ? 'info' : 'warning'} role="status"
            action={contextReadiness.values !== 'pending' ? (
              <Button onClick={() => {
                const current = contextTransitions.begin();
                void contextTransitions.run(current, () => applyContextTransition({
                  generation: current.generation, isCurrent: current.isCurrent,
                })).catch(() => { /* The persistent notice remains until retry succeeds. */ });
              }}>{strings.app.retry}</Button>
            ) : undefined}
          >
            {contextReadiness.values === 'pending'
              ? strings.connection.contextPending
              : contextReadiness.values === 'blocked'
                ? strings.connection.contextBlocked
                : strings.connection.valuesStale}
          </Alert>
        )}

        <Box
          component="main"
          sx={{ flex: 1, minHeight: 0, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}
        >
          {contextReadiness.values === 'blocked' || contextReadiness.values === 'pending' || !scopeReady ? (
            <Typography sx={{ p: 2 }}>
              {contextReadiness.values === 'blocked' ? strings.connection.contextBlocked : !scopeReady ? strings.persona.unavailable : strings.connection.contextPending}
              {!scopeReady && <Button size="small" onClick={() => {
                void principal.refetch();
                if (projectId && modelId) { void servedModel.refetch(); void factGroups.refetch(); }
                else if (!projectsLoading) {
                  initialContextAttemptRef.current = false;
                  setInitialContextRetry(attempt => attempt + 1);
                }
              }}>{strings.app.retry}</Button>}
            </Typography>
          ) : <>
          {mode === 'ask' && (
            <Box
              role="tabpanel"
              id="tabpanel-ask"
              aria-labelledby="tab-ask"
              sx={{ flex: 1, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}
            >
              {projectId ? (
                <Box
                  role="log"
                  aria-live="polite"
                  aria-label={strings.app.chatMessagesAria}
                  sx={{ flex: 1, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}
                >
                  <ExcelChatShell
                    adapter={excelAdapter}
                    t={chatT}
                    projectId={projectId}
                    config={agentConfig.configured ? agentConfig.config : null}
                    activeModelId={modelId}
                    activePersonaId={activePersonaId}
                    scopeNames={scopeNames}
                    workingScope={workingScope} workingContextKey={workingKey}
                    agentConfigured={agentConfig.configured}
                    loading={projectsLoading}
                    error={projectsError}
                    onInsertTable={handleInsertTable}
                    onInsertChart={handleInsertChart}
                    onInsertLocalPivot={handleInsertLocalPivot}
                    onFeedback={handleFeedback}
                  />
                </Box>
              ) : projectsLoading ? (
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <CircularProgress size={24} sx={{ color: tokens.colorPrimary }} />
                </Box>
              ) : (
                // Bug-6370: without a loaded project the Ask tab used to render a
                // blank pane. Show the same empty-state the other tabs use.
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: 3 }}>
                  <Typography sx={{ fontSize: 13, color: tokens.colorTextSecondary, textAlign: 'center' }}>
                    {projectsError || strings.projects.noneSelected}
                  </Typography>
                </Box>
              )}
            </Box>
          )}
          {mode === 'report-builder' && (
            <Box
              role="tabpanel"
              id="tabpanel-report-builder"
              aria-labelledby="tab-report-builder"
              aria-label={strings.app.reportBuilderAria}
              sx={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}
            >
              {projectId && modelId ? (
                <ReportBuilder
                  projectId={projectId}
                  modelId={modelId}
                  serverUrl={activeProfile?.serverUrl || ''}
                  personaId={activePersonaId}
                  scope={workingScope}
                  personaSlug={personaData.activePersona?.slug || null}
                  modelsList={modelsList}
                  tenantSlug={activeProfile?.tenantId || ''}
                  projectSlug={projectsList.find(p => p.id === projectId)?.slug || ''}
                />
              ) : projectsLoading ? (
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <CircularProgress size={24} sx={{ color: tokens.colorPrimary }} />
                </Box>
              ) : (
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: 3 }}>
                  <Typography sx={{ fontSize: 13, color: tokens.colorTextSecondary, textAlign: 'center' }}>
                    {projectsError || strings.projects.noneSelected}
                  </Typography>
                </Box>
              )}
            </Box>
          )}
          {mode === 'kpi' && (
            <Box
              role="tabpanel"
              id="tabpanel-kpi"
              aria-labelledby="tab-kpi"
              aria-label={strings.app.kpiScorecardAria}
              sx={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}
            >
              {projectId && modelId ? (
                <KpiPanel
                  projectId={projectId}
                  modelId={modelId}
                  personaId={activePersonaId}
                  scope={workingScope}
                  onInsertTable={async (headers, rows) => {
                    // Bug-6737 / R1 Finding 1: wrap the raw insert to show
                    // an outcome-derived toast (same pattern as the chart
                    // wrapper below). The KpiPanel discards the result, so
                    // without this wrapper a post-step failure or even a
                    // success goes un-toasted.
                    try {
                      // Bug-6915: anchor at the active cell instead of A1.
                      const tableResult = await excelInsertTable(headers, rows, { useActiveCell: true });
                      const toastCall = describeTableInsertResult(tableResult.address !== null, rows.length, tableResult.postStepWarning, tableResult.blocked);
                      if (toastCall) showToast(toastCall.message, toastCall.severity);
                      return tableResult;
                    } catch {
                      showToast(strings.toasts.insertTableFailed, 'error');
                      return { address: null, postStepWarning: false };
                    }
                  }}
                  onInsertChart={async (headers, rows) => {
                    // R1 Finding 5: handle the chart outcome properly --
                    // show toast on success/warning and catch failures
                    // instead of discarding postStepWarning and leaving
                    // errors as unhandled promise rejections.
                    try {
                      const chartResult = await excelInsertChart(headers, rows, 'columnClustered');
                      const toastCall = describeChartInsertResult(chartResult.address !== null, chartResult.postStepWarning);
                      if (toastCall) showToast(toastCall.message, toastCall.severity);
                      return chartResult.address;
                    } catch {
                      showToast(strings.toasts.chartInsertFailed, 'error');
                      return null;
                    }
                  }}
                  onInsertScorecard={excelInsertKpiScorecard}
                  connectionName={TESSALLITE_CONNECTION_NAME}
                  modelSlug={modelsList.find(m => m.id === modelId)?.slug || null}
                />
              ) : projectsLoading ? (
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <CircularProgress size={24} sx={{ color: tokens.colorPrimary }} />
                </Box>
              ) : (
                <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: 3 }}>
                  <Typography sx={{ fontSize: 13, color: tokens.colorTextSecondary, textAlign: 'center' }}>
                    {projectsError || strings.projects.noneSelected}
                  </Typography>
                </Box>
              )}
            </Box>
          )}
          </>}
        </Box>

        <AppFooter
          personas={personaData.personas}
          activePersonaId={activePersonaId}
          connected={connected}
          reconnecting={offlineBanner}
        />
      </Box>

      <GlossaryModal
        open={glossaryOpen}
        onClose={() => setGlossaryOpen(false)}
        entries={scopeReady ? glossaryEntries ?? [] : []}
      />

      <DrillPanel
        open={drillOpen && drillContextKey === workingKey}
        onClose={() => setDrillOpen(false)}
        measureId={drillMeasureId}
        measureName={drillMeasureName}
        context={drill.context}
        workingContextKey={workingKey}
        projectId={drill.projectId}
        modelId={drill.modelId}
        onInsertSheet={handleDrillInsertSheet}
      />

      <DiagnosticsPanel
        open={diagnosticsOpen}
        onClose={() => setDiagnosticsOpen(false)}
      />
    </ThemeProvider>
  );
}

export default function App() {
  const auth = useAuth();
  // A fresh sign-in gets a fresh catalogue, query cache and transition queue.
  // Token rotation keeps the current authenticated tree mounted.
  const queryClient = useMemo(createAppQueryClient, [auth.authState]);
  return (
    <QueryClientProvider key={auth.authState} client={queryClient}>
      <ToastProvider>
        <ConfirmProvider>
          <AppInner auth={auth} />
        </ConfirmProvider>
      </ToastProvider>
    </QueryClientProvider>
  );
}
