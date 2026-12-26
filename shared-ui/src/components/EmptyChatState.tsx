import { useLayoutEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useConversationStore } from "../stores/conversationStore";
import type { AgentTurnScope } from "../types/adapter";
import { Box, Chip, Typography } from "@mui/material";
import { AutoAwesomeOutlined } from "@mui/icons-material";
import { useChatContext } from "../providers/ChatProvider";

export function EmptyChatState({ compact = false, onModelChange, onSelectExample, workingScope, workingContextKey }: {
  workingContextKey?: string;
  compact?: boolean;
  onModelChange?: (model: string | null) => void;
  onSelectExample?: (text: string, model: string) => void;
  workingScope?: AgentTurnScope;
}) {
  const { t, adapter, projectId, activeModelId } = useChatContext();
  const conversationId = useConversationStore((s) => s.activeConversationId);
  const pendingModel = useConversationStore((s) => s.pendingModelId);
  const pendingPersona = useConversationStore((s) => s.pendingPersonaId);
  // Standalone uses the picker's conversation query. Web and Excel already
  // supply the model and persona that will be used for the next turn.
  const hostModel = workingScope?.expectedModelId === undefined
    ? activeModelId : workingScope.expectedModelId;
  const conversation = useQuery({
    queryKey: ["conversation", projectId, conversationId],
    queryFn: () => adapter.getConversation(projectId, conversationId!),
    enabled: !!conversationId && hostModel === undefined && !!onSelectExample,
  });
  const saved = conversationId && hostModel === undefined && conversation.isSuccess && !conversation.isFetching
    ? conversation.data : undefined;
  const modelId = hostModel !== undefined ? hostModel
    : conversationId ? saved?.pinned_model_id : pendingModel;
  // Only standalone resolves the pin here. The last confirmed pin decides which
  // draft example still applies, also while a reload runs or after it failed.
  const confirmed = conversationId ? conversation.data : undefined;
  const confirmedModel = conversationId ? confirmed?.pinned_model_id : pendingModel;
  useLayoutEffect(() => {
    if (hostModel === undefined && (!conversationId || confirmed)) onModelChange?.(confirmedModel ?? null);
  }, [hostModel, conversationId, confirmed, confirmedModel, onModelChange]);
  const personas = { ...(workingScope?.expectedModelPersonas ?? saved?.model_personas) };
  const personaId = modelId && (personas[modelId] ?? (workingScope?.expectedModelPersonas
    ? null : saved ? saved.persona_id : pendingPersona));
  if (modelId) delete personas[modelId];
  const groups = workingScope?.modelFactGroups;
  const selection = {
    example_model_id: modelId!,
    ...(personaId ? { persona_id: personaId } : {}),
    ...(workingScope?.factGroupId ? { fact_group_id: workingScope.factGroupId } : {}),
    ...(Object.keys(personas).length ? { model_personas: JSON.stringify(personas) } : {}),
    ...(groups && Object.keys(groups).length ? { model_fact_groups: JSON.stringify(groups) } : {}),
  };
  const canSuggest = !!projectId && !!modelId && !saved?.requires_persona_reselection && !!onSelectExample;
  const models = useQuery({
    queryKey: ["selectable-models", projectId, conversationId, workingContextKey, selection],
    queryFn: () => adapter.getSelectableModels(projectId, selection),
    enabled: canSuggest,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
  const examples = canSuggest && models.isSuccess && !models.isFetching
    ? models.data.find((model) => model.id === modelId)?.example_questions ?? []
    : [];

  return (
    <Box
      sx={{
        minHeight: "100%",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexDirection: "column",
        gap: compact ? 0.5 : 1,
        color: "text.secondary",
        ...(compact ? { px: 2, textAlign: "center" } : {}),
      }}
    >
      {compact && <AutoAwesomeOutlined sx={{ fontSize: 40, color: "#A67C00" }} />}
      <Typography
        variant="h6"
        color="text.secondary"
        sx={compact ? { fontSize: 14, fontWeight: 600 } : undefined}
      >
        {compact ? t("chat.compactEmptyTitle") : t("chat.emptyTitle")}
      </Typography>
      <Typography
        variant="body2"
        color="text.secondary"
        sx={compact ? { fontSize: 12 } : undefined}
      >
        {compact ? t("chat.compactEmptyHint") : t("chat.emptyHint")}
      </Typography>
      {examples.length > 0 && onSelectExample && (
        <Box sx={{ display: "flex", flexWrap: "wrap", justifyContent: "center", gap: 0.5, mt: 1 }}>
          {examples.map((example) => (
            <Chip key={example} label={example} variant="outlined" onClick={() => onSelectExample(example, modelId!)}
              sx={{ height: "auto", maxWidth: "100%", "& .MuiChip-label": {
                whiteSpace: "normal", overflowWrap: "anywhere", py: 0.75,
              } }} />
          ))}
        </Box>
      )}
    </Box>
  );
}
