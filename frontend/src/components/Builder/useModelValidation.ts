/**
 * Wires the validation tray to its producers (F-026-01).
 *
 * Subscribes to the model-alerts endpoint (the structural validation engine's
 * output, shared with the Model Health tab via the same `["alerts", ...]`
 * query-key family so revalidation invalidates both) and merges in the
 * client-side structural rules, then publishes the combined issue list into
 * the builder store for ValidationTray / StatusBar.
 *
 * The model service revalidates the model in the same request as every table,
 * join and fact-group write. When the builder's copy of that structure
 * changes, the alerts are read again at once, so a fact-group fault the
 * server finds, or clears, reaches the tray without waiting for the next poll.
 */
import { useEffect, useMemo, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { FactGroup, Join, ModelAlert, ModelTable } from "../../api/types";
import { alertsApi } from "../../api/client";
import { useT } from "../../i18n";
import { useBuilderStore, type ValidationIssue } from "../../store/builderStore";
import { computeStructuralIssues, mapAlertsToIssues } from "./modelValidation";

const FACT_GROUP_CATEGORY = "invalid_fact_group";
const ALERT_PAGE_SIZE = 500;

async function listFactGroupAlerts(projectId: string, modelId: string): Promise<ModelAlert[]> {
  const alerts: ModelAlert[] = [];
  for (let offset = 0; ; offset += ALERT_PAGE_SIZE) {
    const page = await alertsApi.list(projectId, modelId, {
      category: FACT_GROUP_CATEGORY,
      limit: ALERT_PAGE_SIZE,
      offset,
    });
    alerts.push(...page);
    if (page.length < ALERT_PAGE_SIZE) return alerts;
  }
}

function issuesSignature(issues: ValidationIssue[]): string {
  return issues.map((i) => `${i.id}|${i.severity}|${i.message}`).join("\n");
}

/** What the server's structural validation reads: tables and their types,
 *  join endpoints and fact-group membership. */
function structureSignature(tables: ModelTable[], joins: Join[], factGroups?: FactGroup[]): string {
  return JSON.stringify([
    tables.map((table) => [table.id, table.table_type, table.alias_of_table_id ?? null]),
    joins.map((join) => [join.id, join.left_table_id, join.right_table_id]),
    (factGroups ?? []).map((group) => [group.id, group.table_bindings.map((binding) => binding.model_table_id)]),
  ]);
}

export function useModelValidation(
  projectId: string,
  modelId: string,
  args: {
    tables: ModelTable[];
    joins: Join[];
    hasTarget: boolean;
    /** Read only to notice a fact-group change; the server checks the groups. */
    factGroups?: FactGroup[];
    /** Gate evaluation until the builder's data fetches have settled, so the
     *  tray never flashes issues computed from half-loaded data. */
    ready: boolean;
  },
) {
  const { tables, joins, hasTarget, factGroups, ready } = args;
  const t = useT();
  const displayLocale = useBuilderStore((s) => s.displayLocale);
  const setValidationIssues = useBuilderStore((s) => s.setValidationIssues);

  const alerts = useQuery({
    queryKey: ["alerts", projectId, modelId, "tray"],
    queryFn: async () => {
      const [general, factGroups] = await Promise.all([
        alertsApi.list(projectId, modelId, { limit: ALERT_PAGE_SIZE }),
        listFactGroupAlerts(projectId, modelId),
      ]);
      // The filtered result owns this category. A general fetch racing a
      // resolution must not put a resolved fact-group alert back in the tray.
      const byId = new Map(general.filter((alert) => alert.category !== FACT_GROUP_CATEGORY)
        .map((alert) => [alert.id, alert]));
      for (const alert of factGroups) byId.set(alert.id, alert);
      return [...byId.values()];
    },
    refetchInterval: 30000,
    enabled: ready && Boolean(projectId) && Boolean(modelId),
  });

  const queryClient = useQueryClient();
  const structure = useMemo(
    () => (ready ? structureSignature(tables, joins, factGroups) : null),
    [ready, tables, joins, factGroups],
  );
  const seenStructure = useRef<{ modelId: string; signature: string } | null>(null);
  useEffect(() => {
    if (structure === null) return;
    const seen = seenStructure.current;
    seenStructure.current = { modelId, signature: structure };
    if (seen?.modelId === modelId && seen.signature !== structure) {
      void queryClient.invalidateQueries({ queryKey: ["alerts", projectId, modelId] });
    }
  }, [structure, projectId, modelId, queryClient]);

  // F-026-03: distinguish "no server alerts" from "the alerts feed failed to
  // load". Collapsing both into an empty list makes an unreachable validation
  // engine look like a clean model. On query error we keep the last-known
  // server alerts (React Query retains `data` as stale on a failed refetch) and
  // add a persistent, retryable "validation unavailable" issue so the tray
  // never presents a broken feed as no problems.
  const alertsError = alerts.isError;

  // `t` is intentionally not a dependency: useT returns a fresh closure every
  // render (see Bug-1010), which would re-run the effect each render. The
  // locale value drives re-translation instead.
  /* eslint-disable react-hooks/exhaustive-deps */
  useEffect(() => {
    if (!ready) return;
    const feedIssue: ValidationIssue[] = alertsError
      ? [
          {
            id: "validation-feed-unavailable",
            severity: "warning",
            message: t("validation.feed.unavailable"),
          },
        ]
      : [];
    const issues = [
      ...feedIssue,
      ...mapAlertsToIssues(t, alerts.data ?? []),
      ...computeStructuralIssues(t, tables, joins, hasTarget),
    ];
    const current = useBuilderStore.getState().validationIssues;
    if (issuesSignature(current) === issuesSignature(issues)) return;
    setValidationIssues(issues);
  }, [
    ready,
    alerts.data,
    alertsError,
    tables,
    joins,
    hasTarget,
    displayLocale,
    setValidationIssues,
  ]);
  /* eslint-enable react-hooks/exhaustive-deps */
}
