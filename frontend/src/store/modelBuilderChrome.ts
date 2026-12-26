import { create } from "zustand";
import { safeLocalGet, safeLocalSet } from "../utils/safeLocalStorage";

/**
 * Model Builder page chrome shared with the app shell: whether the header is
 * expanded (the shell hides its green app bar while the compact header is
 * shown) and whether the Ctrl+K search dialog is open (the app bar search
 * field opens the same dialog). Header state is remembered like the toolbelt.
 */
const HEADER_KEY = "builder.header.expanded";

interface ModelBuilderChromeState {
  headerExpanded: boolean;
  toggleHeader: () => void;
  searchOpen: boolean;
  setSearchOpen: (open: boolean) => void;
}

export const useModelBuilderChrome = create<ModelBuilderChromeState>()((set) => ({
  headerExpanded: safeLocalGet(HEADER_KEY, "false") === "true",
  toggleHeader: () =>
    set((s) => {
      const next = !s.headerExpanded;
      safeLocalSet(HEADER_KEY, String(next));
      return { headerExpanded: next };
    }),
  searchOpen: false,
  setSearchOpen: (open) => set({ searchOpen: open }),
}));
