import { useId, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Chip,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { useT } from "../../../i18n";
import { formatDateTime } from "../../../i18n/dates";
import {
  useModel,
  useTargetAvailability,
  useSources,
  useAllModelTables,
  useDimensions,
  useMeasures,
} from "../../../api/hooks";
import {
  glossaryApi,
  queryRouterApiClient,
} from "../../../api/client";
import type {
  ModelTableWithAttributes,
  TableAttribute,
} from "../../../api/types_domains/sources_schema";
import PersonaPicker from "../../Persona/PersonaPicker";
import { extractApiError } from "../../../utils/extractApiError";
import AttributeExportMenu from "./AttributeExportMenu";
import {
  buildAttributeRows,
  buildGlossaryIndex,
  buildModelSelectSql,
  selectableColumnNames,
  type AttributeRow,
  type ExportLabels,
} from "./attributeRows";

export default function ModelTab() {
  const t = useT();
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const pid = projectId ?? "";
  const mid = modelId ?? "";
  const availability = useTargetAvailability(pid, mid, {query: true});
  const working = availability.working;
  const { personaId, setPersonaId } = working;
  const selectLabelId = useId();
  const [copied, setCopied] = useState(false);
  const queryClient = useQueryClient();

  const model = useModel(pid, mid);
  const sources = useSources(pid, mid);
  const sourceIds = useMemo(
    () => (sources.data ?? []).map((s) => s.id),
    [sources.data],
  );
  const sortedSourceIds = useMemo(() => [...sourceIds].sort(), [sourceIds]);
  const tables = useAllModelTables(pid, mid, sourceIds);
  const dimensions = useDimensions(pid, mid);
  const measures = useMeasures(pid, mid);

  const tableList = useMemo(() => tables.data ?? [], [tables.data]);
  const batchRows = queryClient.getQueryData<ModelTableWithAttributes[]>([
    "allModelTables",
    pid,
    mid,
    sortedSourceIds,
  ]) ?? [];

  const glossary = useQuery({
    queryKey: ["glossary", pid, mid, "approved", working.contextKey],
    queryFn: () => glossaryApi.list(pid, mid, "approved", { scope: working.scope }),
    enabled: !!pid && !!mid && working.ready,
  });

  const attributesByTable = useMemo(() => {
    const map = new Map<string, TableAttribute[]>();
    for (const row of batchRows) {
      map.set(row.table.id, row.attributes);
    }
    for (const table of tableList) {
      if (!map.has(table.id)) {
        map.set(table.id, []);
      }
    }
    return map;
  }, [batchRows, tableList]);

  const glossaryByColumnId = useMemo(
    () => buildGlossaryIndex(glossary.data ?? []),
    [glossary.data],
  );

  const rows = useMemo<AttributeRow[]>(
    () =>
      buildAttributeRows({
        tables: tableList,
        attributesByTable,
        glossaryByColumnId,
      }),
    [tableList, attributesByTable, glossaryByColumnId],
  );

  const exportLabels = useMemo<ExportLabels>(
    () => ({
      headers: [
        t("modelDetails.colIndex"),
        t("modelDetails.colName"),
        t("modelDetails.colType"),
        t("modelDetails.colDisplay"),
        t("modelDetails.colDescription"),
        t("modelDetails.colKind"),
        t("modelDetails.colSource"),
        t("modelDetails.colFormula"),
      ],
      kindPhysical: t("modelDetails.kindPhysical"),
      kindUda: t("modelDetails.kindUda"),
    }),
    [t],
  );

  const slug = model.data?.slug ?? "";

  // The model's queryable columns (dimension + base-measure names). The binder
  // resolves SELECT references against these names only, so the source SELECT
  // must be built from them — not from raw physical attribute names, which
  // would fail to bind and force a fall back to the logical query.
  const selectableNames = useMemo(
    () =>
      selectableColumnNames({
        dimensions: (dimensions.data ?? []).filter(d => availability.allows("dimension", d.id)),
        measures: (measures.data ?? []).filter(m => availability.allows("measure", m.id)),
      }),
    [dimensions.data, measures.data, availability.contextKey, availability.targets, availability.ready],
  );

  // Logical model-level SELECT over every queryable column. Sent to the router
  // to be rewritten into the physical, joined, dialect-translated query — so
  // the result includes dimension-table columns reached via joins, not just
  // the fact-grain star that `SELECT *` degrades to.
  const modelSelectSql = useMemo(
    () => buildModelSelectSql(slug, selectableNames),
    [slug, selectableNames],
  );

  // Explain returns the routed SQL only when it may be disclosed in this scope.
  const selectReady = working.ready && availability.ready;
  const select = useQuery({
    queryKey: ["modelDetailsSelect", mid, personaId, modelSelectSql, working.scope],
    queryFn: () =>
      queryRouterApiClient.explain(
        {
          model_id: mid,
          raw_query: modelSelectSql,
          dialect: "postgresql",
          ...working.request,
        },
        personaId,
      ),
    enabled: !!mid && !!modelSelectSql && selectReady,
    retry: false,
  });

  const rewritten = select.data?.rewritten_query;
  const routedSql = selectReady && !select.isError && rewritten?.trim() ? rewritten : null;
  const selectText = routedSql ?? modelSelectSql;
  const selectLabel = routedSql
    ? (select.data?.route_type === "source" ? "modelDetails.sourceSelect" : "modelDetails.routedSelect")
    : "modelDetails.logicalSelect";
  const selectNotice = selectReady && select.isError
    ? extractApiError(select.error, t("modelDetails.selectFailed"))
    : selectReady && select.data && !routedSql
      ? select.data.reason || t("modelDetails.selectFailed")
      : null;

  function handleCopySelect() {
    if (!selectText || !selectReady) return;
    navigator.clipboard.writeText(selectText).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  }

  const isLoading =
    model.isLoading ||
    sources.isLoading ||
    tables.isLoading;

  return (
    <Box>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ mb: 2, flexWrap: "wrap", gap: 1 }}
      >
        <PersonaPicker
          projectId={pid}
          modelId={mid}
          value={personaId}
          onChange={setPersonaId}
          factGroupValue={working.factGroupId}
          onFactGroupChange={working.setFactGroupId}
          principalKey={working.scope.principalKey}
          disabled={!working.scope.principalKey}
          forAudience
          label={t("modelDetails.persona")}
        />
        <Box sx={{ flex: 1 }} />
        {/* Bug-9023: the model's data-freshness date. */}
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="model-data-refreshed"
        >
          {model.data?.trust_meta?.data_refreshed_at
            ? t("modelFreshness.dataRefreshed", {
                time: formatDateTime(model.data.trust_meta.data_refreshed_at),
              })
            : t("modelFreshness.notRefreshed")}
        </Typography>
        <AttributeExportMenu
          rows={rows}
          labels={exportLabels}
          baseName={`${slug || "model"}-attributes`}
        />
      </Stack>

      {!isLoading && rows.length === 0 ? (
        <Alert severity="info">{t("modelDetails.noAttributes")}</Alert>
      ) : (
        <TableContainer sx={{ maxHeight: "45vh", mb: 2 }}>
          <Table size="small" stickyHeader>
            <TableHead>
              <TableRow>
                <TableCell>{t("modelDetails.colIndex")}</TableCell>
                <TableCell>{t("modelDetails.colName")}</TableCell>
                <TableCell>{t("modelDetails.colType")}</TableCell>
                <TableCell>{t("modelDetails.colDisplay")}</TableCell>
                <TableCell>{t("modelDetails.colDescription")}</TableCell>
                <TableCell>{t("modelDetails.colKind")}</TableCell>
                <TableCell>{t("modelDetails.colSource")}</TableCell>
                <TableCell>{t("modelDetails.colFormula")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={`${row.kind}:${row.id}`} hover
                  aria-disabled={!availability.allows(row.kind === "physical" ? "column" : "user_defined_attribute", row.id)}
                  title={availability.reason(row.kind === "physical" ? "column" : "user_defined_attribute", row.id)}
                  sx={{opacity: availability.allows(row.kind === "physical" ? "column" : "user_defined_attribute", row.id) ? 1 : 0.45}}>
                  <TableCell>{row.index}</TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {row.name}
                  </TableCell>
                  <TableCell>{row.dataType}</TableCell>
                  <TableCell>{row.displayName}</TableCell>
                  <TableCell><bdi>{row.description || "—"}</bdi></TableCell>
                  <TableCell>
                    <Chip
                      size="small"
                      label={
                        row.kind === "user_defined"
                          ? t("modelDetails.kindUda")
                          : t("modelDetails.kindPhysical")
                      }
                      color={row.kind === "user_defined" ? "secondary" : "default"}
                      variant="outlined"
                    />
                  </TableCell>
                  <TableCell>{row.sourceTable}</TableCell>
                  <TableCell
                    sx={{ fontFamily: "monospace", whiteSpace: "pre-wrap" }}
                  >
                    {row.formula || "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Box sx={{ display: "flex", alignItems: "center", mb: 0.5 }}>
        <Typography id={selectLabelId} variant="subtitle2" sx={{ flex: 1 }}>
          {t(selectLabel)}
        </Typography>
        <Tooltip
          title={copied ? t("modelDetails.copied") : t("modelDetails.copySelect")}
        >
          <span>
            <IconButton
              size="small"
              aria-label={t("modelDetails.copySelect")}
              onClick={handleCopySelect}
              disabled={!selectText || !selectReady}
            >
              <ContentCopyIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
      </Box>
      {selectNotice && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {selectNotice}
        </Alert>
      )}
      <TextField
        value={selectText}
        multiline
        minRows={4}
        maxRows={14}
        fullWidth
        InputProps={{ readOnly: true }}
        inputProps={{ "aria-labelledby": selectLabelId }}
        sx={{ "& textarea": { fontFamily: "monospace", fontSize: 12 } }}
      />
    </Box>
  );
}
