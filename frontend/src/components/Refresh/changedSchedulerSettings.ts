import type { AISchedulerConfig, ModelAISchedulerConfigUpdate } from "../../api/types";

export function changedSchedulerSettings(
  saved: AISchedulerConfig | undefined,
  edits: ModelAISchedulerConfigUpdate,
): ModelAISchedulerConfigUpdate {
  if (!saved) return {};
  return Object.fromEntries(
    Object.entries(edits).filter(([field, value]) => saved[field as keyof AISchedulerConfig] !== value),
  );
}
