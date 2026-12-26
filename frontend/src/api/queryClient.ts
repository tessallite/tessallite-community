import { QueryClient } from "@tanstack/react-query";

// Shared by the app provider and session teardown so logout clears the cache
// used by every query and mutation, including chat turns.
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: 1, staleTime: 30_000 },
  },
});
