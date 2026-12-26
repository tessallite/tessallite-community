import type { RefreshPolicyCreate } from "../../api/types";
import type { RebuildMethod } from "./RebuildMethodPicker";

interface PolicyPayloadInput {
  method: RebuildMethod;
  cron: string | null | undefined;
  incrementalColumn: string;
  incrementalColumnId?: string | null;
  /** The modeller's append-only declaration; the scheduler withdraws it when the source breaks it. */
  appendOnlyDeclared: boolean;
  lookbackDays: number;
  fullRebuildIntervalDays: number | null;
}

/** Builds the aggregate refresh settings sent by the editor. */
export function buildAggregateRefreshPolicy({
  method,
  cron,
  incrementalColumn,
  incrementalColumnId = null,
  appendOnlyDeclared,
  lookbackDays,
  fullRebuildIntervalDays,
}: PolicyPayloadInput): RefreshPolicyCreate {
  const incremental = method === "incremental";
  return {
    refresh_mode: incremental ? "incremental" : "scheduled",
    cron_expression: cron ?? null,
    incremental_column: incremental ? incrementalColumn || null : null,
    incremental_column_id: incremental ? incrementalColumnId || null : null,
    incremental_lookback: incremental ? lookbackDays : null,
    incremental_append_only: incremental && appendOnlyDeclared,
    full_rebuild_interval_days: incremental ? fullRebuildIntervalDays : null,
    is_enabled: Boolean(cron),
  };
}
