// Fact-group and path assistant (revival plan Lane 3a, D1).
//
// Lists what the model-service assistant found for the draft model, with the
// evidence and ranked options. Nothing is applied automatically: an option runs
// only when the modeller presses Apply. Bug-10504: the option's writes (table
// alias, join and fact-group changes) go to the model service in one call that
// applies them all or none and records the acceptance (who, when, option,
// evidence) in the same transaction. Options that need a judgement the
// assistant cannot make are shown as guidance.
import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import { factGroupAssistantApi } from "../../api/client";
import { useFactGroupAssistant, useJoins, useTargetAvailability } from "../../api/hooks";
import type {
  FactGroup,
  FactGroupAssistantApplyError,
  FactGroupAssistantDecision,
  FactGroupAssistantItem,
  FactGroupAssistantOperation,
  FactGroupAssistantOption,
  FactGroupAssistantPathPair,
  FactGroupPathPreview,
  Join,
  JoinCreate,
  ModelTable,
  ModelTableCreate,
} from "../../api/types";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { extractApiError } from "../../utils/extractApiError";
import { joinCardinalityLabel } from "../../utils/joinCardinalityLabels";
import { useConfirm } from "../Confirm";

/** Options Apply can carry out; the rest are shown as guidance. */
const APPLICABLE = new Set([
  "apply_suggested_groups",
  "add_tables",
  "split_group",
  "merge_groups",
  "remove_indirect_join",
  "remove_closing_join",
  "alias_dimension",
  "alias_dimension_per_role",
  "alias_fact",
]);

interface Props {
  projectId: string;
  modelId: string;
  groups: FactGroup[];
  tablesById: Map<string, ModelTable>;
  readOnly: boolean;
  onEditGroup: (group: FactGroup) => void;
}

function members(group: FactGroup): string[] {
  return group.table_bindings.map((binding) => binding.model_table_id);
}

function bindings(ids: Iterable<string>) {
  return [...new Set(ids)].map((id) => ({ model_table_id: id }));
}

export default function FactGroupAssistant({
  projectId,
  modelId,
  groups,
  tablesById,
  readOnly,
  onEditGroup,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const confirm = useConfirm();
  const assistant = useFactGroupAssistant(projectId, modelId, !readOnly);
  const joins = useJoins(projectId, modelId);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<{
    pair: FactGroupAssistantPathPair;
    data: FactGroupPathPreview | null;
    error: string | null;
  } | null>(null);

  const context = useRef(availability.contextKey);
  context.current = availability.contextKey;

  const joinsById = useMemo(
    () => new Map((joins.data ?? []).map((join) => [join.id, join])),
    [joins.data],
  );
  const groupsById = useMemo(() => new Map(groups.map((g) => [g.id, g])), [groups]);

  const tableName = (id: string) => {
    const table = tablesById.get(id);
    return table?.display_name || table?.alias || t("factGroupAssistant.unavailableTable");
  };
  const tableNames = (ids: string[] = []) => ids.map(tableName).join(", ");
  const joinName = (id?: string) => {
    const join = id ? joinsById.get(id) : undefined;
    if (!join) return t("factGroupAssistant.unavailableJoin");
    const keys = join.key_pair_labels?.join(` ${t("joins.and")} `)
      || (join.left_column_name && join.right_column_name ? `${join.left_column_name} = ${join.right_column_name}` : "");
    return `${tableName(join.left_table_id)} ↔ ${tableName(join.right_table_id)}${keys ? ` (${keys})` : ""}`;
  };
  const groupName = (id: string | null) =>
    (id && groupsById.get(id)?.name) || t("factGroupAssistant.unnamedGroup");

  function refresh() {
    return Promise.all(
      ["factGroupAssistant", "factGroups", "joins", "modelTables", "allModelTables"].map(
        (key) => qc.invalidateQueries({ queryKey: [key] }),
      ),
    );
  }

  /** The join that recreates ``join`` with ``table`` replaced by ``replacement``. */
  function rejoin(join: Join, replaceLeft: boolean, replaceRight: boolean, replacement: string): JoinCreate {
    return {
      left_table_id: replaceLeft ? replacement : join.left_table_id,
      right_table_id: replaceRight ? replacement : join.right_table_id,
      join_type: join.join_type as JoinCreate["join_type"],
      cardinality: (join.cardinality ?? null) as JoinCreate["cardinality"],
      ...(join.key_pairs ? { key_pairs: join.key_pairs } : {
        left_column_name: join.left_column_name!, right_column_name: join.right_column_name!,
      }),
    };
  }

  function aliasOf(table: ModelTable, suffix: string, ref: string): FactGroupAssistantOperation {
    return {
      op: "create_table_alias",
      ref,
      source_id: table.source_id,
      table: {
        table_type: table.table_type as ModelTableCreate["table_type"],
        physical_name: table.physical_name,
        display_name: `${table.display_name || table.alias} (${suffix})`,
        alias_of_table_id: table.id,
      },
    };
  }

  function roleAliasWrites(item: FactGroupAssistantItem, option: FactGroupAssistantOption): FactGroupAssistantOperation[] {
    const table = option.table_id ? tablesById.get(option.table_id) : undefined;
    const join = option.join_id ? joinsById.get(option.join_id) : undefined;
    if (!table || !join || (!join.key_pairs && !(join.left_column_name && join.right_column_name))) {
      throw new Error(t("factGroupAssistant.error.missingJoin"));
    }
    const onLeft = join.left_table_id === table.id;
    const other = onLeft ? join.right_table_id : join.left_table_id;
    // A join's tables are fixed once created: recreate it on the alias with the
    // same columns, type, cardinality and population role, then drop the old one.
    const writes: FactGroupAssistantOperation[] = [
      aliasOf(table, tableName(other), "@alias"),
      { op: "create_join", join: rejoin(join, onLeft, !onLeft, "@alias"), copy_population_from_join_id: join.id },
      { op: "delete_join", join_id: join.id },
    ];
    const group = item.group_id ? groupsById.get(item.group_id) : undefined;
    if (group) {
      writes.push({
        op: "update_fact_group",
        group_id: group.id,
        table_bindings: bindings([...members(group), "@alias"]),
      });
    }
    return writes;
  }

  /** A canonical fact may have one group; each other group gets an alias of it,
   * with copies of the fact's joins to that group's tables. */
  function factAliasWrites(option: FactGroupAssistantOption): FactGroupAssistantOperation[] {
    const fact = option.table_id ? tablesById.get(option.table_id) : undefined;
    if (!fact) throw new Error(t("factGroupAssistant.error.missingJoin"));
    const writes: FactGroupAssistantOperation[] = [];
    for (const [index, groupId] of (option.group_ids ?? []).entries()) {
      const group = groupsById.get(groupId);
      if (!group) continue;
      const ref = `@alias_${index}`;
      writes.push(aliasOf(fact, group.name, ref));
      const groupTables = new Set(members(group));
      for (const join of joins.data ?? []) {
        const onLeft = join.left_table_id === fact.id && groupTables.has(join.right_table_id);
        const onRight = join.right_table_id === fact.id && groupTables.has(join.left_table_id);
        if ((!onLeft && !onRight) || (!join.key_pairs && !(join.left_column_name && join.right_column_name))) continue;
        writes.push({ op: "create_join", join: rejoin(join, onLeft, onRight, ref), copy_population_from_join_id: join.id });
      }
      writes.push({
        op: "update_fact_group",
        group_id: group.id,
        table_bindings: bindings(members(group).map((id) => (id === fact.id ? ref : id))),
      });
    }
    return writes;
  }

  /** Every write the option needs, in order. The server applies them all or none. */
  function writesFor(item: FactGroupAssistantItem, option: FactGroupAssistantOption): FactGroupAssistantOperation[] {
    const group = item.group_id ? groupsById.get(item.group_id) : undefined;
    switch (option.code) {
      case "apply_suggested_groups": {
        const available = new Set(groups);
        const suggestedFacts = new Set(item.suggestions.flatMap((suggestion) => suggestion.fact_table_ids));
        const writes = item.suggestions.map((suggestion): FactGroupAssistantOperation => {
          const existing = [...available].find((candidate) =>
            members(candidate).some((id) => suggestion.fact_table_ids.includes(id)));
          if (existing) available.delete(existing);
          return existing
            ? {
                op: "update_fact_group",
                group_id: existing.id,
                table_bindings: bindings(suggestion.member_table_ids),
              }
            : { op: "create_fact_group", name: suggestion.name, table_bindings: bindings(suggestion.member_table_ids) };
        });
        const superseded = [...available].filter((candidate) => members(candidate).some((id) => suggestedFacts.has(id)));
        return [...superseded.map((candidate): FactGroupAssistantOperation => ({
          op: "delete_fact_group", group_id: candidate.id,
        })), ...writes];
      }
      case "add_tables":
        if (!group) return [];
        return [{
          op: "update_fact_group",
          group_id: group.id,
          table_bindings: bindings([...members(group), ...(option.table_ids ?? [])]),
        }];
      case "split_group": {
        if (!group) return [];
        if (!option.components) {
          onEditGroup(group);
          return [];
        }
        const moved = new Set(option.components.slice(1).flat());
        return [
          {
            op: "update_fact_group",
            group_id: group.id,
            table_bindings: bindings(members(group).filter((id) => !moved.has(id))),
          },
          ...option.components.slice(1).map((component, index): FactGroupAssistantOperation => ({
            op: "create_fact_group",
            name: `${group.name} ${index + 2}`,
            table_bindings: bindings(component),
          })),
        ];
      }
      case "merge_groups": {
        const [keep, drop] = (option.group_ids ?? []).map((id) => groupsById.get(id));
        if (!keep || !drop) return [];
        return [
          { op: "update_fact_group", group_id: keep.id, table_bindings: bindings([...members(keep), ...members(drop)]) },
          { op: "delete_fact_group", group_id: drop.id },
        ];
      }
      case "remove_indirect_join":
      case "remove_closing_join":
        return option.join_id ? [{ op: "delete_join", join_id: option.join_id }] : [];
      case "alias_dimension":
      case "alias_dimension_per_role":
        return roleAliasWrites(item, option);
      case "alias_fact":
        return factAliasWrites(option);
    }
    return [];
  }

  /** Bug-10504: the failed step, its objects and the reason; nothing was saved. */
  function failureMessage(err: unknown): string {
    const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail as
      | FactGroupAssistantApplyError
      | undefined;
    if (detail && typeof detail === "object" && detail.code === "assistant_apply_step_failed") {
      return t("factGroupAssistant.error.stepFailed", {
        step: String(detail.step),
        count: String(detail.step_count),
        operation: t(`factGroupAssistant.operation.${detail.operation}`),
        target: detail.target,
        reason: detail.reason.replace(/[.\s]+$/, ""),
      });
    }
    return extractApiError(err, t("factGroupAssistant.error.apply"));
  }

  async function apply(item: FactGroupAssistantItem, option: FactGroupAssistantOption) {
    const contextKey = availability.contextKey;
    if (option.code.startsWith("remove_")) {
      const ok = await confirm({
        title: t("factGroupAssistant.confirmRemoveTitle"),
        message: t("factGroupAssistant.confirmRemoveMessage", { join: joinName(option.join_id) }),
        confirmLabel: t("factGroupAssistant.apply"),
      });
      if (!ok) return;
    }
    setBusy(`${item.key}:${option.code}`);
    setError(null);
    try {
      availability.assertCurrent(contextKey);
      item.table_ids.forEach((id) => availability.assertAvailable("table", id));
      const operations = writesFor(item, option);
      operations.forEach((operation) => {
        if (operation.op === "create_fact_group" || operation.op === "update_fact_group") {
          if (operation.op === "update_fact_group") {
            const prior = groupsById.get(operation.group_id);
            if (!prior && availability.scoped) availability.assertAvailable("table", undefined);
            prior?.table_bindings.forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
          }
          operation.table_bindings?.forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
        } else if (operation.op === "delete_fact_group") {
          const prior = groupsById.get(operation.group_id);
          if (!prior && availability.scoped) availability.assertAvailable("table", undefined);
          prior?.table_bindings.forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
        } else if (availability.scoped) {
          // Alias/new-join and stored name-only join operations lack served target identity.
          availability.assertAvailable("column", undefined);
        }
      });
      const request = {
        decision: {
          item_key: item.key,
          item_kind: item.kind,
          option_code: option.code,
          option: { ...option },
          evidence: {
            severity: item.severity,
            situation: item.situation,
            table_ids: item.table_ids,
            join_ids: item.join_ids,
            proofs: item.path_pairs.map((pair) => ({ key: pair.key, proof: pair.proof })),
          },
        },
        operations,
      };
      for (;;) {
        try {
          await factGroupAssistantApi.apply(projectId, modelId, request);
          break;
        } catch (err) {
          const detail = (err as { response?: { data?: { detail?: FactGroupAssistantApplyError } } })
            ?.response?.data?.detail;
          const operation = detail && operations[detail.step - 1];
          if (operation?.op !== "delete_fact_group" || operation.confirmed_binding_ids || !detail?.fact_group_binding_ids?.length) throw err;
          const confirmed = await confirm({
            title: t("factGroups.deleteTitle"), message: detail.reason, confirmLabel: t("factGroupAssistant.apply"),
          });
          if (!confirmed) return;
          availability.assertCurrent(contextKey);
          operation.confirmed_binding_ids = detail.fact_group_binding_ids;
        }
      }
      await qc.invalidateQueries({ queryKey: ["conformedDimensions", projectId, modelId] });
    } catch (err) {
      setError(failureMessage(err));
    } finally {
      // Keep the options disabled until fresh groups and joins are loaded, so
      // the next Apply never works from the state before this one.
      await refresh();
      setBusy(null);
    }
  }

  async function openPreview(item: FactGroupAssistantItem, pair: FactGroupAssistantPathPair) {
    if (availability.scoped) { setError(t("workingTarget.rawPreview")); return; }
    const contextKey = availability.contextKey;
    setPreview({ pair, data: null, error: null });
    try {
      const data = await factGroupAssistantApi.preview(projectId, modelId, {
        item_key: item.key,
        pair_key: pair.key,
      });
      availability.assertCurrent(contextKey);
      setPreview({ pair, data, error: null });
    } catch (err) {
      if (context.current !== contextKey) return;
      setPreview({ pair, data: null, error: extractApiError(err, t("factGroupAssistant.error.preview")) });
    }
  }

  useEffect(() => { setPreview(null); }, [availability.contextKey]);

  function describe(item: FactGroupAssistantItem): string {
    if (item.kind === "several_paths") {
      return t(`factGroupAssistant.situation.${item.situation ?? "direct_vs_indirect"}`, {
        table: tableName(item.path_pairs[0]?.target_table_id ?? ""),
        tables: tableNames(item.table_ids),
      });
    }
    if (item.kind === "suggested_groups") {
      return item.suggestions
        .map((s) => `${s.name}: ${tableNames(s.member_table_ids)}`)
        .join(" · ");
    }
    return t(`factGroupAssistant.detail.${item.kind}`, {
      group: groupName(item.group_id),
      tables: tableNames(item.table_ids),
    });
  }

  function optionLabel(option: FactGroupAssistantOption, recorded = false): string {
    // A successful removal leaves no live join to name on the next refresh.
    if (recorded && (!option.join_id || !joinsById.has(option.join_id))) {
      if (option.code === "remove_closing_join") return t("factGroupAssistant.removedClosingJoin");
      if (option.code === "remove_indirect_join") return t("factGroupAssistant.removedIndirectJoin");
    }
    const key = `factGroupAssistant.option.${option.code}`;
    const label = t(key, {
      join: joinName(option.join_id),
      table: option.table_id ? tableName(option.table_id) : "",
      tables: tableNames(option.table_ids),
      cardinality: joinCardinalityLabel(t, option.cardinality),
    });
    return recorded && label === key ? t("factGroupAssistant.recordedAction") : label;
  }

  function decisionText(decision: FactGroupAssistantDecision): string {
    // Audit evidence can be supplied by older or external clients.
    const { join_id, table_id, table_ids, cardinality } = decision.option;
    const hasDisplayFields =
      (join_id == null || typeof join_id === "string")
      && (table_id == null || typeof table_id === "string")
      && (table_ids === undefined || (Array.isArray(table_ids) && table_ids.every((id) => typeof id === "string")))
      && (cardinality == null || typeof cardinality === "string");
    const option = hasDisplayFields ? optionLabel({
      code: decision.option_code,
      join_id: join_id ?? undefined,
      table_id: table_id ?? undefined,
      table_ids,
      cardinality,
    }, true) : t("factGroupAssistant.recordedAction");
    return decision.decided_at
      ? t("factGroupAssistant.lastDecision", {
          option,
          by: decision.decided_by,
          at: formatDateTime(decision.decided_at),
        })
      : t("factGroupAssistant.lastDecisionUndated", { option, by: decision.decided_by });
  }

  function proofText(pair: FactGroupAssistantPathPair): string {
    const proof = pair.proof;
    if (!proof) return t("factGroupAssistant.proof.pending");
    if (!proof.measured) return t("factGroupAssistant.proof.unmeasured", { reason: proof.reason ?? "" });
    if (proof.equivalent) return t("factGroupAssistant.proof.equivalent");
    return t("factGroupAssistant.proof.differs", { count: proof.metrics.n_differing ?? "?" });
  }

  if (readOnly) return null;
  const items = assistant.data?.items ?? [];

  return (
    <Box mb={2} data-testid="fact-group-assistant">
      <Box display="flex" alignItems="center" gap={1} mb={1}>
        <Typography variant="subtitle2" fontWeight={700}>{t("factGroupAssistant.title")}</Typography>
        {assistant.data && assistant.data.blocking > 0 && (
          <Chip size="small" color="error" label={t("factGroupAssistant.blockingCount", { count: assistant.data.blocking })} />
        )}
      </Box>
      {error && <Alert severity="error" sx={{ mb: 1 }}>{error}</Alert>}
      {assistant.isLoading && <CircularProgress size={18} />}
      {assistant.isError && (
        <Alert severity="warning">{extractApiError(assistant.error, t("factGroupAssistant.error.load"))}</Alert>
      )}
      {assistant.data && items.length === 0 && (
        <Typography variant="body2" color="text.secondary">{t("factGroupAssistant.noItems")}</Typography>
      )}
      <Stack spacing={1}>
        {items.map((item) => (
          <Card key={item.key} variant="outlined" data-testid={`assistant-item-${item.kind}`} aria-disabled={!item.table_ids.every((id) => availability.allows("table", id))}
            title={item.table_ids.some((id) => !availability.allows("table", id)) ? t("workingTarget.unavailable") : ""}
            sx={{ filter: item.table_ids.every((id) => availability.allows("table", id)) ? undefined : "grayscale(1)", opacity: item.table_ids.every((id) => availability.allows("table", id)) ? 1 : 0.45 }}>
            <CardContent sx={{ py: 1.25, "&:last-child": { pb: 1.25 } }}>
              <Box display="flex" alignItems="center" gap={1} flexWrap="wrap">
                <Typography variant="subtitle2">
                  {t(`factGroupAssistant.kind.${item.kind}`, { group: groupName(item.group_id) })}
                </Typography>
                {item.blocking && <Chip size="small" color="error" label={t("factGroupAssistant.blocksDeploy")} />}
                {!item.blocking && item.severity === "warning" && (
                  <Chip size="small" color="warning" label={t("factGroupAssistant.warning")} />
                )}
              </Box>
              <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>{describe(item)}</Typography>
              {item.path_pairs.map((pair) => (
                <Box key={pair.key} display="flex" alignItems="center" gap={1} mt={0.5} flexWrap="wrap">
                  <Typography variant="caption">
                    {t("factGroupAssistant.pathPair", {
                      from: tableName(pair.anchor_table_id),
                      to: tableName(pair.target_table_id),
                      planned: pair.planned_join_ids.map(joinName).join(" → "),
                      alternative: pair.alternative_join_ids.map(joinName).join(" → "),
                    })}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">{proofText(pair)}</Typography>
                  <Button size="small" disabled={availability.scoped} title={availability.scoped ? t("workingTarget.rawPreview") : ""} onClick={() => openPreview(item, pair)}>{t("factGroupAssistant.preview")}</Button>
                </Box>
              ))}
              <Stack direction="row" spacing={1} mt={1} flexWrap="wrap" useFlexGap>
                {item.options.map((option) => (
                  APPLICABLE.has(option.code) ? (
                    <Button
                      key={option.code}
                      size="small"
                      variant="outlined"
                      disabled={busy !== null || !item.table_ids.every((id) => availability.allows("table", id)) || (availability.scoped && ["alias_dimension", "alias_dimension_per_role", "alias_fact", "remove_indirect_join", "remove_closing_join"].includes(option.code))}
                      onClick={() => apply(item, option)}
                    >
                      {busy === `${item.key}:${option.code}` ? <CircularProgress size={14} /> : optionLabel(option)}
                    </Button>
                  ) : (
                    <Typography key={option.code} variant="caption" color="text.secondary">
                      {optionLabel(option)}
                    </Typography>
                  )
                ))}
              </Stack>
            </CardContent>
          </Card>
        ))}
      </Stack>
      {(assistant.data?.decisions.length ?? 0) > 0 && (
        <Typography variant="caption" color="text.secondary" display="block" mt={1}>
          {decisionText(assistant.data!.decisions[0])}
        </Typography>
      )}

      <Dialog open={preview !== null} onClose={() => setPreview(null)} maxWidth="md" fullWidth>
        <DialogTitle>
          {preview && t("factGroupAssistant.previewTitle", { table: tableName(preview.pair.target_table_id) })}
        </DialogTitle>
        <DialogContent>
          {preview && !preview.data && !preview.error && <CircularProgress size={20} />}
          {preview?.error && <Alert severity="error">{preview.error}</Alert>}
          {preview?.data && (
            <>
              <Typography variant="body2" mb={1}>
                {t("factGroupAssistant.previewTotals", {
                  rowsPlanned: String(preview.data.totals.n_rows_planned ?? ""),
                  rowsAlternative: String(preview.data.totals.n_rows_alternative ?? ""),
                  totalPlanned: String(preview.data.totals.total_planned ?? ""),
                  totalAlternative: String(preview.data.totals.total_alternative ?? ""),
                  differing: String(preview.data.totals.n_differing ?? ""),
                })}
              </Typography>
              {preview.data.rows.length === 0 ? (
                <Typography variant="body2" color="text.secondary">{t("factGroupAssistant.previewNoDifference")}</Typography>
              ) : (
                <Box sx={{ overflowX: "auto" }}>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        {preview.data.columns.map((column) => <TableCell key={column}>{column}</TableCell>)}
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {preview.data.rows.map((row, index) => (
                        <TableRow key={index}>
                          {preview.data!.columns.map((column) => (
                            <TableCell key={column}>{String(row[column] ?? "")}</TableCell>
                          ))}
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </Box>
              )}
            </>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPreview(null)}>{t("factGroupAssistant.close")}</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

