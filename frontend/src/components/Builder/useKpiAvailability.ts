import { replaceEqualDeep, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useMemo, useRef } from "react";
import { kpisApi } from "../../api/client";
import type { FieldSurfaceScope, Kpi, KpiCreate, KpiHistoryDefinition, KpiUpdate } from "../../api/types";
import { useT } from "../../i18n";
import { isChildScoredComposite } from "../KpiWizard/expressionBuilder";
import type { CommandOp, HistoryAction } from "./useCanvasHistory";

/** The same server catalogue gates direct KPI actions and history replay. */
export function useKpiAvailability(projectId: string, modelId: string, scoped: boolean,
  working: { contextKey: string; ready: boolean; scope: FieldSurfaceScope },
  assertAvailable: (kind: "dimension" | "measure", id: string) => void) {
  const t = useT();
  const qc = useQueryClient();
  const queryKey = ["kpis", projectId, modelId, "working", working.scope];
  const catalogue = useQuery({
    queryKey,
    queryFn: () => kpisApi.list(projectId, modelId, undefined, false, working.scope),
    enabled: scoped && working.ready,
  });
  const scopeReady = !scoped || (working.ready && catalogue.isSuccess && catalogue.fetchStatus === "idle");
  const ids = useMemo(() => new Set(catalogue.data?.map(row => row.id)), [catalogue.data]);
  const current = useRef(working);
  useLayoutEffect(() => {
    current.current = working;
    return () => { current.current = { ...working, ready: false }; };
  }, [working]);

  function unavailable(id: string) {
    return scoped && (!scopeReady || !ids.has(id));
  }

  // A confirmation or preview may outlive the selection or a catalogue refresh.
  function assertKpi(id?: string, key = working.contextKey) {
    if (current.current.contextKey !== key) throw new Error(t("workingTarget.changed"));
    if (!scoped) return;
    const state = qc.getQueryState<Kpi[]>(queryKey);
    if (!current.current.ready || state?.status !== "success" || state.fetchStatus !== "idle" ||
        state.isInvalidated || !state.data) throw new Error(t("workingTarget.waiting"));
    if (id !== undefined && !state.data.some(row => row.id === id)) throw new Error(t("workingTarget.unavailable"));
  }

  async function qualifyReplay(op: CommandOp) {
    let qualifiedComposite: Kpi | undefined;
    const check = () => {
      assertKpi(op.kind === "create" ? undefined : op.id);
      const recovery = (op.data as KpiHistoryDefinition | undefined)?.composition_recovery;
      recovery?.child_ids.forEach(id => assertKpi(id));
      if (op.kind === "delete") return;
      if (qualifiedComposite && !qc.getQueryData<Kpi[]>(queryKey)?.includes(qualifiedComposite))
        throw new Error(t("workingTarget.changed"));
      const { parent_kpi_id, target_measure_id, time_dimension_id } = op.data ?? {};
      if (typeof parent_kpi_id === "string") assertKpi(parent_kpi_id);
      if (typeof target_measure_id === "string") assertAvailable("measure", target_measure_id);
      if (typeof time_dimension_id === "string") assertAvailable("dimension", time_dimension_id);
    };
    check();
    if (op.kind === "update" && op.id) {
      const row = qc.getQueryData<Kpi[]>(queryKey)?.find(item => item.id === op.id);
      if (row && isChildScoredComposite(row.kpi_type, row.expression) && !row.business_definition &&
          !op.data?.expression && !op.data?.business_definition) {
        // The catalogue has already bound every child. A scalar preview cannot
        // qualify a child score, so only unchanged calculation inputs may pass.
        for (const [field, value] of Object.entries(op.data ?? {})) {
          if (field === "description" || field === "display_name" || field === "display_folder") continue;
          const stored = row[field as keyof Kpi];
          if (replaceEqualDeep(stored, value) !== stored) throw new Error(t("workingTarget.draft"));
        }
        qualifiedComposite = row;
        return check;
      }
      // The edit preview merges the historical patch with the current definition.
      await kpisApi.evaluateAdhoc(projectId, modelId, {
        edit: { kpi_id: op.id, changes: op.data as KpiUpdate },
      }, working.scope);
    } else if (op.kind === "create") {
      const data = op.data as unknown as KpiCreate | undefined;
      // Without a live row, only a self-contained authoring preview can qualify.
      if (!data?.business_definition && (!data?.expression ||
          (data.target_measure_id && !data.target_expression))) throw new Error(t("workingTarget.draft"));
      await kpisApi.evaluateAdhoc(projectId, modelId, {
        ...(data.business_definition ? { business_definition: data.business_definition }
          : { expression: data.expression, target_expression: data.target_expression }),
        time_dimension: data.time_dimension_id, direction: data.direction,
        calc_agg_mode: data.calc_agg_mode, inner_agg: data.inner_agg, inner_grain: data.inner_grain,
        outer_agg: data.outer_agg, presentation_meta: data.presentation_meta, trend_period: data.trend_period,
      }, working.scope);
    }
    return check;
  }
  function guardKpiReplay(action: HistoryAction, reverse: boolean) {
    if (scoped && action.type === "command" && action.entity === "kpi")
      return qualifyReplay(reverse ? action.undo : action.redo);
  }
  return { scopeReady, unavailable, assertKpi, guardKpiReplay };
}
