import { useEffect, useState } from "react";

/** A checklist dismissal lasts for one continuous visit to a model. */
export function useVisitChecklistDismissal(modelId: string | undefined) {
  const [dismissedModelId, setDismissedModelId] = useState<string | null>(null);
  useEffect(() => setDismissedModelId(null), [modelId]);
  return {
    dismissed: !!modelId && dismissedModelId === modelId,
    dismiss: () => setDismissedModelId(modelId ?? null),
  };
}
