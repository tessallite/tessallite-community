import { useEffect, useState } from "react";
import { useIsMutating, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";

/**
 * Reads settings for an editing screen.
 *
 * The screen shows the editor only after a read made since it opened has
 * succeeded, never on a cached copy: a cached value can be one another
 * administrator has since replaced, and saving it would restore it.
 * ``ready`` stays true after that read; later refreshes reach the open
 * fields through SettingFieldRenderer, which keeps unsaved edits. Saving
 * requires a successful, settled read whose values the editor has received.
 * The caller keeps the query key stable for the lifetime of the editor.
 */
export function useFreshSettingsQuery<T>(
  queryKey: QueryKey,
  loadSettings: (signal: AbortSignal) => Promise<T>,
) {
  const client = useQueryClient();
  const [openingUpdateCount, setOpeningUpdateCount] = useState<number | null>(null);
  const [ready, setReady] = useState(false);
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => loadSettings(signal),
    enabled: openingUpdateCount !== null,
  });
  useEffect(() => {
    const filter = { queryKey, exact: true };
    // Another observer may keep an old request alive after the editor closes.
    // Cancel it and mark the cached data stale before enabling the opening read.
    void client.cancelQueries(filter);
    void client.invalidateQueries({ ...filter, refetchType: "none" });
    setOpeningUpdateCount(client.getQueryState(queryKey)?.dataUpdateCount ?? 0);
  }, [client, queryKey]);

  const mutations = { mutationKey: queryKey, exact: true };
  const writePending = useIsMutating(mutations) > 0;
  const { data, fetchStatus, isSuccess } = query;
  const readSettled = isSuccess && fetchStatus === "idle";
  if (!ready && openingUpdateCount !== null && readSettled) {
    // A successful read advances the count even if its values are unchanged.
    const current = client.getQueryState(queryKey);
    if (current && current.dataUpdateCount > openingUpdateCount && current.data === data) {
      setReady(true);
    }
  }

  function isWriteBlocked() {
    // A read or write can change the cache before its observer renders again.
    const current = client.getQueryState(queryKey);
    return !ready
      || !readSettled
      || writePending
      || current?.status !== "success"
      || current.fetchStatus !== "idle"
      || current.data !== data
      || client.isMutating(mutations) > 0;
  }

  return { query, ready, isWriteBlocked };
}
