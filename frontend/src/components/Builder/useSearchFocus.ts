import { useEffect } from "react";
import { useBuilderStore, type SearchFocusKind } from "../../store/builderStore";

const HIGHLIGHT_MS = 2500;

/**
 * Ctrl+K search target for a panel list: once the row tagged
 * `data-search-id="<id>"` is rendered, scroll it into view, keep it
 * highlighted briefly, then clear the request. Returns the id to highlight.
 */
export function useSearchFocus(kind: SearchFocusKind, rowsReady: boolean): string | null {
  const focus = useBuilderStore((s) => s.searchFocus);
  const setSearchFocus = useBuilderStore((s) => s.setSearchFocus);
  const id = focus?.kind === kind ? focus.id : null;

  useEffect(() => {
    if (!id || !rowsReady) return;
    const el = document.querySelector<HTMLElement>(`[data-search-id="${CSS.escape(id)}"]`);
    el?.scrollIntoView?.({ block: "center" });
    const timer = window.setTimeout(() => setSearchFocus(null), HIGHLIGHT_MS);
    return () => window.clearTimeout(timer);
  }, [id, rowsReady, setSearchFocus]);

  return id;
}

/** Row style for the search highlight. */
export const searchHighlightSx = {
  outline: "2px solid",
  outlineColor: "primary.main",
  outlineOffset: -2,
  bgcolor: "action.selected",
} as const;
