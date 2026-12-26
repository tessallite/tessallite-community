import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { CancelledError, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Box,
  Button,
  CircularProgress,
  Divider,
  IconButton,
  InputAdornment,
  List,
  ListItemButton,
  ListItemText,
  Paper,
  Stack,
  TextField,
  Tooltip,
  Typography,
  Alert,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import DeleteIcon from "@mui/icons-material/DeleteOutline";
import PushPinIcon from "@mui/icons-material/PushPin";
import PushPinOutlinedIcon from "@mui/icons-material/PushPinOutlined";
import SearchIcon from "@mui/icons-material/Search";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import {
  agentApi,
  type AgentConversation,
} from "../api/agentApi";
import { mainAppAdapter, setModelPersonaWriteBarrier } from "../api/agentChatAdapter";
import { useProject, useBuilderWorkingScope } from "../api/hooks";
import PersonaPicker from "../components/Persona/PersonaPicker";
import { useBuilderStore, workingModelKey } from "../store/builderStore";
import { useSessionGuard } from "../api/auth";
import { useConfirm } from "../components/Confirm/useConfirm";
import HelpIconButton from "../components/HelpIconButton";
import { useT } from "../i18n";
import { formatDate, formatDateTime } from "../i18n/dates";
import { useChartTheme } from "../theme/echartsTheme";
import chartsCss from "../assets/charts.min.css?raw";
import {
  ChatProvider,
  ChatCanvas,
  ModelPicker,
  TraceDrawer,
  useConversationStore,
  type TurnResponse,
  type AgentTurnScope,
} from "@tessallite/shared-ui";

export default function AgentChat() {
  const t = useT();
  const chartTheme = useChartTheme();
  const { tenantId, projectId } = useParams<{
    tenantId: string;
    projectId: string;
  }>();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const project = useProject(projectId!);
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const confirm = useConfirm();
  const [traceTurn, setTraceTurn] = useState<TurnResponse | null>(null);
  const pageActive = useRef(true);
  useEffect(() => {
    pageActive.current = true;
    return () => { pageActive.current = false; };
  }, []);

  const activeConversationId = useConversationStore(
    (s: { activeConversationId: string | null }) => s.activeConversationId,
  );
  const setActiveConversation = useConversationStore(
    (s: { setActiveConversation: (id: string | null) => void }) => s.setActiveConversation,
  );
  const pendingModelPersonaId = useConversationStore(
    (s: { pendingPersonaId: string | null }) => s.pendingPersonaId,
  );
  const setPendingModelPersonaId = useConversationStore(
    (s: { setPendingPersonaId: (id: string | null) => void }) => s.setPendingPersonaId,
  );
  const conversationIdFromUrl = searchParams.get("conversation");

  // Apply each link once. Later user selections and session resets take precedence.
  const appliedLink = useRef<string | null>(null);
  useEffect(() => {
    if (!isCurrentSession() || appliedLink.current === conversationIdFromUrl) return;
    appliedLink.current = conversationIdFromUrl;
    if (conversationIdFromUrl && conversationIdFromUrl !== activeConversationId) {
      setActiveConversation(conversationIdFromUrl);
    }
  }, [
    isCurrentSession,
    activeConversationId,
    conversationIdFromUrl,
    setActiveConversation,
  ]);

  const selectConversation = useCallback((id: string | null) => {
    if (!isCurrentSession()) return;
    setActiveConversation(id);
    if (id === conversationIdFromUrl) return;
    const next = new URLSearchParams(searchParams);
    if (id) next.set("conversation", id);
    else next.delete("conversation");
    setSearchParams(next, { replace: true });
  }, [conversationIdFromUrl, isCurrentSession, searchParams, setActiveConversation, setSearchParams]);

  const configQuery = useQuery({
    queryKey: ["agent-config", projectId],
    queryFn: () => agentApi.getConfig(projectId!),
    enabled: Boolean(projectId),
  });

  const conversationsQuery = useQuery({
    queryKey: ["conversations", projectId],
    queryFn: () => agentApi.listConversations(projectId!),
    enabled: Boolean(projectId) && configQuery.data?.enabled === true,
  });

  const activeConversation = useMemo(
    () =>
      (conversationsQuery.data ?? []).find(
        (conversation) => conversation.id === activeConversationId,
      ) ?? null,
    [conversationsQuery.data, activeConversationId],
  );
  const pendingModelId = useConversationStore((state) => state.pendingModelId);
  const selectedModelId = activeConversationId ? (activeConversation?.pinned_model_id ?? null) : pendingModelId;

  const [modelPersonaSelection, setModelPersonaSelection] =
    useState<string | null>(null);
  const [modelPersonaError, setModelPersonaError] = useState<string | null>(null);
  const [otherContextsExpanded, setOtherContextsExpanded] = useState(false);
  const selections = useBuilderStore((state) => state.workingSelections);
  const principal = useBuilderStore((state) => state.workingPrincipal);
  const selectableModels = useQuery({
    queryKey: ["selectable-models", projectId],
    queryFn: () => agentApi.getSelectableModels(projectId!),
    enabled: !!projectId && configQuery.data?.enabled === true,
    retry: false,
  });
  const personaAuthority = useMemo(() => {
    const persisted = { ...(activeConversation?.model_personas ?? {}) };
    if (selectedModelId) {
      const homePersona = activeConversation ? activeConversation.model_personas?.[selectedModelId] ?? activeConversation.persona_id : modelPersonaSelection;
      if (homePersona) persisted[selectedModelId] = homePersona;
      else delete persisted[selectedModelId];
    }
    return persisted;
  }, [activeConversation, selectedModelId, modelPersonaSelection]);
  const foreignModels = (selectableModels.data ?? []).filter((model) => model.id !== selectedModelId);
  // Discovery admits Builder choices into this chat. Remember only membership,
  // so a partial reload cannot remove a choice or add one mid-answer.
  const streaming = useConversationStore((state) => state.isStreaming);
  const context = JSON.stringify([tenantId, principal, projectId, activeConversationId, selectedModelId]);
  const retained = useBuilderStore((state) => state.chatGroupModels[context]) ?? [];
  const rememberGroups = useBuilderStore((state) => state.setChatGroupModels);
  const groupIds = new Set(retained);
  if (!streaming) {
    for (const model of foreignModels) groupIds.add(model.id);
  }
  const selectedGroups = [...groupIds].filter((id) =>
    selections[workingModelKey(projectId!, id)]?.factGroupId);
  useLayoutEffect(() => {
    if (selectedGroups.length !== retained.length ||
        selectedGroups.some((id, index) => id !== retained[index])) {
      rememberGroups(context, selectedGroups);
    }
  }, [context, rememberGroups, retained, selectedGroups]);
  const setForeignGroup = (id: string, factGroupId: string | null) => {
    if (factGroupId && !selectedGroups.includes(id)) {
      rememberGroups(context, [...selectedGroups, id]);
    }
    useBuilderStore.getState().setWorkingSelection(projectId!, id, { factGroupId });
  };
  const requestedForeignIds = [...new Set([
    ...Object.keys(personaAuthority).filter((id) => id !== selectedModelId),
    ...selectedGroups,
  ])];
  const unavailableIds = requestedForeignIds.filter((id) => !foreignModels.some((model) => model.id === id));
  const working = useBuilderWorkingScope(
    projectId ?? "", selectedModelId ?? "", selectedGroups, true, personaAuthority,
  );
  // Renewal revalidates model metadata under a new cache key. Only a
  // confirmed deployment change supersedes the turn, not a cache miss.
  const version = working.scope.deployedVersionId;
  const confirmedVersion = useRef(version);
  useEffect(() => {
    if (version) confirmedVersion.current = version;
  }, [version]);
  const turnScope: AgentTurnScope = {
    ...(working.factGroupId && selectedModelId ? { factGroupId: working.factGroupId } : {}),
    ...(Object.keys(working.modelFactGroups).length ? { modelFactGroups: working.modelFactGroups } : {}),
    expectedModelId: selectedModelId,
    expectedModelPersonas: personaAuthority,
  };
  const activeRef = useRef(activeConversationId);
  activeRef.current = activeConversationId;

  // Keep a new-conversation selection in the shared store, but do not let a
  // stale conversation-list query overwrite an in-flight persona update on an
  // already active conversation. The list query is the eventual authority for
  // that active conversation and will resync the picker when its persona_id
  // changes.
  useEffect(() => {
    if (!activeConversation && !activeConversationId) {
      setModelPersonaSelection(pendingModelPersonaId);
    }
  }, [activeConversation, activeConversationId, pendingModelPersonaId]);

  useEffect(() => {
    if (isCurrentSession() && activeConversation) {
      setModelPersonaSelection(activeConversation.persona_id);
      setPendingModelPersonaId(activeConversation.persona_id);
    }
  }, [
    isCurrentSession,
    activeConversation?.id,
    activeConversation?.persona_id,
    setPendingModelPersonaId,
  ]);

  const createConv = useMutation({
    mutationFn: () =>
      mainAppAdapter.createConversation(projectId!, {
        pinnedModelId: selectedModelId,
        personaId: modelPersonaSelection,
        ...(Object.keys(personaAuthority).length ? { modelPersonas: personaAuthority } : {}),
      }),
    onSuccess: (c) => {
      if (!pageActive.current || !isCurrentSession()) return;
      selectConversation(c.id);
      qc.invalidateQueries({ queryKey: ["conversations", projectId] });
    },
  });

  const updateModelPersona = useMutation({
    mutationFn: (args: { conversationId: string; personaId?: string | null; modelPersonas?: Record<string, string> }) => {
      if (!isCurrentSession()) throw new CancelledError();
      return agentApi.patchConversation(projectId!, args.conversationId, args.modelPersonas
        ? { model_personas: args.modelPersonas } : { persona_id: args.personaId ?? null });
    },
    onMutate: async (_args) => {
      await qc.cancelQueries({ queryKey: ["conversations", projectId] });
      if (!isCurrentSession()) throw new CancelledError();
      const previous = qc.getQueryData<AgentConversation[]>([
        "conversations", projectId,
      ]);
      // Keep the picker and conversation list on the persisted value while
      // PATCH is in flight. Optimistically changing either one lets Agent
      // Chat display an authority that the backend has not accepted yet.
      return {
        previous,
        prior: activeConversation?.persona_id ?? modelPersonaSelection,
      };
    },
    onSuccess: (updated, args) => {
      if (!pageActive.current || !isCurrentSession()) return;
      qc.setQueryData<AgentConversation[]>(["conversations", projectId], (rows) =>
        rows?.map((row) => row.id === args.conversationId
          ? { ...row, ...updated, ...(args.modelPersonas && !updated?.model_personas ? { model_personas: args.modelPersonas } : {}),
              ...(!args.modelPersonas && updated?.persona_id === undefined ? { persona_id: args.personaId ?? null } : {}) }
          : row));
      if (activeRef.current === args.conversationId) {
        const persisted = args.modelPersonas
          ? updated?.model_personas?.[selectedModelId ?? ""] ?? args.modelPersonas[selectedModelId ?? ""] ?? null
          : updated?.persona_id ?? args.personaId ?? null;
        setModelPersonaSelection(persisted);
        setPendingModelPersonaId(persisted);
        setModelPersonaError(null);
      }
      qc.invalidateQueries({ queryKey: ["conversation", projectId, args.conversationId] });
    },
    onError: (err: any, args, context) => {
      if (!pageActive.current || !isCurrentSession()) return;
      if (activeRef.current !== args.conversationId) return;
      if (context?.previous) {
        qc.setQueryData(["conversations", projectId], context.previous);
      }
      const prior = context?.prior ?? null;
      setModelPersonaSelection(prior);
      setPendingModelPersonaId(prior);
      setModelPersonaError(
        err?.response?.data?.detail ?? t("agentChat.modelPersonaSaveFailed"),
      );
    },
  });

  function handleModelPersonaChange(personaId: string | null) {
    const selected = personaId || null;
    setModelPersonaError(null);
    if (activeConversationId) {
      // An active conversation's displayed persona is its persisted execution
      // authority. Hold it steady until the PATCH resolves; ChatCanvas is
      // gated below for the same transition.
      setModelPersonaWriteBarrier(updateModelPersona.mutateAsync({ conversationId: activeConversationId, personaId: selected }));
      return;
    }
    setModelPersonaSelection(selected);
    setPendingModelPersonaId(selected);
  }

  const togglePin = useMutation({
    mutationFn: (args: { id: string; pinned: boolean }) =>
      agentApi.patchConversation(projectId!, args.id, {
        pinned: args.pinned,
      }),
    onSuccess: () => {
      if (!pageActive.current || !isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["conversations", projectId] });
    },
  });

  const deleteConv = useMutation({
    mutationFn: (id: string) => agentApi.deleteConversation(projectId!, id),
    onSuccess: (_data, id) => {
      if (!pageActive.current || !isCurrentSession()) return;
      if (activeRef.current === id) selectConversation(null);
      qc.invalidateQueries({ queryKey: ["conversations", projectId] });
    },
  });

  const handleFeedback = useCallback(
    async (turnId: string, vote: "up" | "down") => {
      if (!projectId || !activeConversationId || !isCurrentSession()) throw new CancelledError();
      await agentApi.submitFeedback(projectId, activeConversationId, turnId, vote);
      if (!isCurrentSession()) return;
      const queryKey = ["turns", projectId, activeConversationId];
      const interrupted = qc.isFetching({ queryKey, exact: true }) > 0;
      await qc.cancelQueries({ queryKey, exact: true });
      if (!isCurrentSession()) return;
      qc.setQueryData<TurnResponse[]>(queryKey, (turns) =>
        turns?.map((turn) => turn.id === turnId
          ? { ...turn, user_feedback: { vote, comment: null } }
          : turn),
      );
      // A cancelled read may also have been fetching a newly completed answer.
      if (interrupted) void qc.invalidateQueries({ queryKey, exact: true });
    },
    [projectId, activeConversationId, isCurrentSession, qc],
  );

  const projectName =
    project.data?.display_name ?? project.data?.slug ?? "";

  const visibility = useMemo(
    () => ({
      showThoughtProcess: Boolean(configQuery.data?.show_thought_process),
      showSemanticQuery: Boolean(configQuery.data?.show_semantic_query),
      showPhysicalQuery: Boolean(configQuery.data?.show_physical_query),
    }),
    [configQuery.data],
  );

  const setForeignPersona = (id: string, personaId: string | null) => {
    if (!activeConversationId) return;
    const next = { ...personaAuthority };
    if (personaId) next[id] = personaId;
    else delete next[id];
    setModelPersonaWriteBarrier(updateModelPersona.mutateAsync({ conversationId: activeConversationId, modelPersonas: next }));
  };

  const headerStrip = (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        px: 1.5,
        py: 0.5,
        borderBottom: 1,
        borderColor: "divider",
        gap: 1,
      }}
    >
      <Tooltip title={t("agentChat.backToProject")}>
        <IconButton
          size="small"
          onClick={() =>
            navigate(`/tenants/${tenantId}/projects/${projectId}`)
          }
        >
          <ArrowBackIcon fontSize="small" />
        </IconButton>
      </Tooltip>
      <Typography variant="h6" fontWeight={700} noWrap>
        {projectName}
        <Typography
          component="span"
          variant="h6"
          fontWeight={400}
          color="text.secondary"
          sx={{ mx: 0.75 }}
        >
          |
        </Typography>
        {t("agentChat.conversationalAgent")}
      </Typography>
      <Box sx={{ ml: "auto", display: "flex", alignItems: "center", gap: 1 }}>
        {configQuery.data?.enabled && <ModelPicker onError={setModelPersonaError} />}
        <PersonaPicker
          projectId={projectId ?? ""} modelId={selectedModelId ?? ""}
          label={t("agentChat.modelPersona")}
          value={activeConversation ? personaAuthority[selectedModelId ?? ""] ?? null : modelPersonaSelection} onChange={handleModelPersonaChange}
          factGroupValue={working.factGroupId} onFactGroupChange={working.setFactGroupId}
          principalKey={working.scope.principalKey}
          disabled={!selectedModelId || updateModelPersona.isPending}
        />
      </Box>
      {modelPersonaError && (
        <Alert severity="error" sx={{ py: 0, ml: 1 }} role="alert">
          {modelPersonaError}
        </Alert>
      )}
      <HelpIconButton href="/help/agent/agent-chat.html" />
    </Box>
  );

  // The header's model selector needs the chat context, so the provider wraps
  // the whole page rather than the conversation pane only. Every page state
  // uses it, so the header is not remounted when the configuration loads.
  const withChat = (page: ReactNode) => (
    <ChatProvider
      adapter={mainAppAdapter}
      initialConversationId={conversationIdFromUrl}
      t={t}
      projectId={projectId!}
      config={configQuery.data ?? null}
    >
      {page}
    </ChatProvider>
  );

  if (configQuery.isLoading) {
    return withChat(
      <Box>
        {headerStrip}
        <Box sx={{ p: 6, textAlign: "center" }}>
          <CircularProgress />
        </Box>
      </Box>
    );
  }

  const confirmedDisabled = configQuery.isSuccess && !configQuery.isPaused &&
    (configQuery.data === null || configQuery.data?.enabled === false);
  const configError = (configQuery.isError || (!configQuery.data?.enabled && !confirmedDisabled)) && (
    <Alert severity="error" action={
      <Button color="inherit" disabled={configQuery.isFetching} onClick={() => void configQuery.refetch()}>
        {t("chat.retry")}
      </Button>
    }>
      {t("agentChat.configLoadFailed")}
    </Alert>
  );

  if (!configQuery.data?.enabled) {
    return withChat(
      <Box>
        {headerStrip}
        <Box sx={{ p: 4, maxWidth: 720, mx: "auto" }}>
          {configError || <Alert severity="warning">{t("agentChat.agentNotEnabled")}</Alert>}
        </Box>
      </Box>
    );
  }

  return withChat(
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "calc(100vh - 64px)",
      }}
    >
      {headerStrip}
      {unavailableIds.map((id) => (
        <Alert key={id} severity="warning" action={<>
          {working.modelFactGroups[id] && <Button color="inherit" onClick={() => setForeignGroup(id, null)}>
            {t("agentChat.clearGroup", { model: id })}
          </Button>}
          {personaAuthority[id] && <Button color="inherit" disabled={updateModelPersona.isPending}
            onClick={() => setForeignPersona(id, null)}>
            {t("agentChat.clearPersona", { model: id })}
          </Button>}
        </>}>
          {t("agentChat.unavailableModel", { model: id })}
        </Alert>
      ))}
      {foreignModels.length > 0 && <Accordion
        disableGutters
        elevation={0}
        expanded={otherContextsExpanded}
        onChange={(_event, expanded) => setOtherContextsExpanded(expanded)}
        TransitionProps={{ unmountOnExit: true }}
        sx={{ flexShrink: 0, "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />}
          id="other-model-contexts-heading" aria-controls="other-model-contexts-content">
          <Typography variant="body2">
            {t("agentChat.otherModelContexts", { count: requestedForeignIds.length })}
          </Typography>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1 }}>
            {t("agentChat.otherModelContextsHelp")}
          </Typography>
          <Stack
            divider={<Divider flexItem />}
            sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
          >
            {foreignModels.map((model) => (
              <Box
                key={model.id}
                role="group"
                aria-label={model.name}
                sx={{
                  display: "grid",
                  gridTemplateColumns: { xs: "1fr", md: "minmax(160px, 260px) 1fr" },
                  alignItems: "center",
                  columnGap: 2,
                  rowGap: 1,
                  px: 2,
                  py: 1.25,
                }}
              >
                <Typography variant="body2" fontWeight={600} noWrap title={model.name}>
                  {model.name}
                </Typography>
                <PersonaPicker
                  projectId={projectId!} modelId={model.id}
                  choicesOnly
                  label={t("persona.defaultLabel")}
                  accessibleName={t("persona.modelLabel", { model: model.name })}
                  factGroupLabel={t("persona.factGroupLabel")}
                  factGroupAccessibleName={t("persona.modelFactGroupLabel", { model: model.name })}
                  principalKey={working.scope.principalKey}
                  value={personaAuthority[model.id] ?? null}
                  disabled={!activeConversationId || updateModelPersona.isPending}
                  onChange={(personaId) => setForeignPersona(model.id, personaId)}
                  factGroupValue={working.modelFactGroups[model.id] ?? null}
                  onFactGroupChange={(factGroupId) => setForeignGroup(model.id, factGroupId)}
                />
              </Box>
            ))}
          </Stack>
        </AccordionDetails>
      </Accordion>}
      {configError}
      {selectableModels.isError && <Alert severity="error">{t("persona.choicesUnavailable")}</Alert>}
      <Box sx={{ display: "flex", flex: 1, minHeight: 0 }}>
        <ConversationList
          conversations={conversationsQuery.data ?? []}
          activeId={activeConversationId}
          loading={conversationsQuery.isLoading}
          disabled={updateModelPersona.isPending || createConv.isPending}
          onSelect={selectConversation}
          onCreate={() => createConv.mutate()}
          onDelete={async (id) => {
            const ok = await confirm({
              title: t("agentChat.deleteConversationTitle"),
              message: t("agentChat.deleteConversationMessage"),
            });
            if (ok) deleteConv.mutate(id);
          }}
          onTogglePin={(id, pinned) =>
            togglePin.mutate({ id, pinned })
          }
        />

        <Divider orientation="vertical" flexItem />

        <Box sx={{ flex: 1, display: "flex", flexDirection: "column" }}>
          {!activeConversationId ? (
            <Box
              sx={{
                p: 6,
                textAlign: "center",
                color: "text.secondary",
              }}
            >
              <Typography>{t("agentChat.selectOrCreate")}</Typography>
            </Box>
          ) : (
            <ChatCanvas
              visibility={visibility}
              onFeedback={handleFeedback}
              feedbackEnabled={Boolean(
                configQuery.data?.feedback_enabled,
              )}
              onOpenTrace={setTraceTurn}
              disabled={updateModelPersona.isPending || !working.ready || !selectableModels.isSuccess ||
                activeConversation?.requires_persona_reselection ||
                configQuery.isError || !activeConversation}
              workingScope={turnScope}
              workingContextKey={JSON.stringify([activeConversationId, principal, version ?? confirmedVersion.current])}
              echartsTheme={chartTheme.chatTheme}
              chartsCss={chartsCss}
            />
          )}
        </Box>

        <TraceDrawer
          open={Boolean(traceTurn)}
          onClose={() => setTraceTurn(null)}
          turn={traceTurn}
          visibility={visibility}
        />
      </Box>
    </Box>
  );
}

const ConversationList = memo(function ConversationList({
  conversations,
  activeId,
  loading,
  disabled,
  onSelect,
  onCreate,
  onDelete,
  onTogglePin,
}: {
  conversations: AgentConversation[];
  activeId: string | null;
  loading: boolean;
  disabled?: boolean;
  onSelect: (id: string | null) => void;
  onCreate: () => void;
  onDelete: (id: string) => void;
  onTogglePin: (id: string, pinned: boolean) => void;
}) {
  const t = useT();
  const [searchTerm, setSearchTerm] = useState("");
  const searchRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        searchRef.current?.focus();
      }
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, []);

  const visible = useMemo(() => {
    let filtered = conversations.filter((c) => !c.deleted_at);
    if (searchTerm.trim()) {
      const lc = searchTerm.toLowerCase();
      filtered = filtered.filter((c) =>
        (c.title ?? "").toLowerCase().includes(lc),
      );
    }
    filtered.sort((a, b) => {
      const ap = a.pinned_at ? 1 : 0;
      const bp = b.pinned_at ? 1 : 0;
      if (ap !== bp) return bp - ap;
      return (
        new Date(b.last_active_at).getTime() -
        new Date(a.last_active_at).getTime()
      );
    });
    return filtered;
  }, [conversations, searchTerm]);

  return (
    <Paper
      square
      variant="outlined"
      sx={{
        width: 280,
        borderRight: 0,
        borderTop: 0,
        borderBottom: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ p: 1.25 }}
      >
        <Typography variant="subtitle2" fontWeight={700}>
          {t("agentChat.conversationsHeader")}
        </Typography>
        <Tooltip title={t("agentChat.newConversationTooltip")}>
          <IconButton size="small" onClick={onCreate} disabled={disabled}>
            <AddIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      </Stack>
      <Box sx={{ px: 1, pb: 0.5 }}>
        <TextField
          inputRef={searchRef}
          size="small"
          placeholder={t("agentChat.searchPlaceholder")}
          value={searchTerm}
          onChange={(e) => setSearchTerm(e.target.value)}
          fullWidth
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <SearchIcon sx={{ fontSize: 16 }} />
              </InputAdornment>
            ),
            sx: { fontSize: 12, py: 0.25 },
          }}
        />
      </Box>
      <Divider />
      {loading ? (
        <Box sx={{ p: 2, textAlign: "center" }}>
          <CircularProgress size={20} />
        </Box>
      ) : (
        <List dense disablePadding sx={{ overflowY: "auto" }}>
          {visible.length === 0 && (
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ p: 2 }}
            >
              {t("agentChat.noConversations")}
            </Typography>
          )}
          {visible.map((c) => (
            <ListItemButton
              key={c.id}
              selected={c.id === activeId}
              onClick={() => onSelect(c.id)}
              disabled={disabled}
            >
              <ListItemText
                primary={
                  c.title
                    ? c.title.length > 60
                      ? c.title.slice(0, 57) + "..."
                      : c.title
                    : formatDate(c.started_at)
                }
                secondary={formatDateTime(
                  c.last_active_at,
                  {
                    month: "short",
                    day: "numeric",
                    hour: "2-digit",
                    minute: "2-digit",
                  },
                )}
                primaryTypographyProps={{
                  variant: "body2",
                  noWrap: true,
                  title: c.title ?? undefined,
                }}
                secondaryTypographyProps={{ variant: "caption" }}
              />
              <Tooltip
                title={
                  c.pinned_at
                    ? t("agentChat.unpinTooltip")
                    : t("agentChat.pinTooltip")
                }
              >
                <IconButton
                  size="small"
                  disabled={disabled}
                  onClick={(e) => {
                    e.stopPropagation();
                    onTogglePin(c.id, !c.pinned_at);
                  }}
                >
                  {c.pinned_at ? (
                    <PushPinIcon fontSize="small" color="primary" />
                  ) : (
                    <PushPinOutlinedIcon fontSize="small" />
                  )}
                </IconButton>
              </Tooltip>
              <IconButton
                aria-label={t("agentChat.deleteConvTooltip")}
                size="small"
                disabled={disabled}
                onClick={(e) => {
                  e.stopPropagation();
                  onDelete(c.id);
                }}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            </ListItemButton>
          ))}
        </List>
      )}
    </Paper>
  );
});
