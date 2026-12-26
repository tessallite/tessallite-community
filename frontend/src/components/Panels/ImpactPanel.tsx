import { useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  Link,
  MenuItem,
  Select,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import SearchIcon from "@mui/icons-material/Search";
import {
  downstreamAssetsApi,
  impactScanApi,
} from "../../api/client";
import {
  useDownstreamAssets,
  useDownstreamAssetSummary,
  useGatewayQueryReferences,
  useModelPolicyAccess,
  useColumnUsage,
} from "../../api/hooks";
import { useConfirm } from "../Confirm";
import { isTenantAdmin } from "../../auth/currentUser";
import { ManagedInCatalogNote } from "./MetadataAuthority";
import { useT } from "../../i18n";
import { formatDate, formatDateTime } from "../../i18n/dates";
import { extractApiError } from "../../utils/extractApiError";
import type {
  AssetType,
  DownstreamAsset,
  DownstreamAssetCreate,
  DownstreamAssetUpdate,
} from "../../api/types";

const ASSET_TYPES: { value: AssetType; label: string }[] = [
  { value: "dashboard", label: "assetType.dashboard" },
  { value: "report", label: "assetType.report" },
  { value: "ml_job", label: "assetType.mlJob" },
  { value: "api", label: "assetType.api" },
  { value: "other", label: "assetType.other" },
];

const TYPE_COLORS: Record<AssetType, "primary" | "secondary" | "success" | "info" | "warning"> = {
  dashboard: "primary",
  report: "secondary",
  ml_job: "success",
  api: "info",
  other: "warning",
};

interface AssetFormState {
  asset_type: AssetType;
  asset_name: string;
  asset_url: string;
  owner: string;
  notes: string;
}

const EMPTY_FORM: AssetFormState = {
  asset_type: "dashboard",
  asset_name: "",
  asset_url: "",
  owner: "",
  notes: "",
};

function assetLink(value: string | null): string | undefined {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined;
  } catch {
    return undefined;
  }
}

export default function ImpactPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();

  const canReadModelPolicy = useModelPolicyAccess(projectId!, modelId!) === true;
  const canReadAudit = isTenantAdmin();
  const [tab, setTab] = useState<"assets" | "audit" | "columns">("assets");
  const visibleTab = (tab === "audit" && !canReadAudit) ||
    (tab === "columns" && !canReadModelPolicy) ? "assets" : tab;
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editId, setEditId] = useState<string | null>(null);
  const [form, setForm] = useState<AssetFormState>(EMPTY_FORM);
  // Bug-8937/R2-B01: createMut/updateMut had no onError at all — a failed
  // save (e.g. a duplicate asset name, a validation error) closed silently
  // with no indication anything went wrong.
  const [saveError, setSaveError] = useState<string | null>(null);
  // Bug-9576 (R3-04, round-2 recheck): deleteMut/scanMut were left out of the
  // Bug-8937 fix above — a failed delete or scan also failed silently.
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [scanError, setScanError] = useState<string | null>(null);

  const assets = useDownstreamAssets(projectId!, modelId!);
  const summary = useDownstreamAssetSummary(projectId!, modelId!);
  const queryRefs = useGatewayQueryReferences(projectId!, modelId!, canReadAudit);
  const columnUsage = useColumnUsage(projectId!, modelId!, canReadModelPolicy);

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["downstream-assets", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["downstream-assets-summary", projectId, modelId] });
  };

  const createMut = useMutation({
    mutationFn: (data: DownstreamAssetCreate) =>
      downstreamAssetsApi.create(projectId!, modelId!, data),
    onSuccess: () => {
      invalidate();
      setDialogOpen(false);
    },
    onError: (err: unknown) => {
      setSaveError(extractApiError(err, t("impact.saveFailed")));
    },
  });

  const updateMut = useMutation({
    mutationFn: ({ id, data }: { id: string; data: DownstreamAssetUpdate }) =>
      downstreamAssetsApi.update(projectId!, modelId!, id, data),
    onSuccess: () => {
      invalidate();
      setDialogOpen(false);
    },
    onError: (err: unknown) => {
      setSaveError(extractApiError(err, t("impact.saveFailed")));
    },
  });

  const deleteMut = useMutation({
    mutationFn: (id: string) =>
      downstreamAssetsApi.delete(projectId!, modelId!, id),
    onSuccess: () => {
      setDeleteError(null);
      invalidate();
    },
    onError: (err: unknown) => {
      setDeleteError(extractApiError(err, t("impact.deleteFailed")));
    },
  });

  const scanMut = useMutation({
    mutationFn: () => impactScanApi.scan(projectId!, modelId!),
    onSuccess: () => {
      setScanError(null);
      qc.invalidateQueries({ queryKey: ["gateway-query-refs", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["column-usage", projectId, modelId] });
    },
    onError: (err: unknown) => {
      setScanError(extractApiError(err, t("impact.scanFailed")));
    },
  });

  const openCreate = () => {
    setEditId(null);
    setForm(EMPTY_FORM);
    setSaveError(null);
    setDialogOpen(true);
  };

  const openEdit = (a: DownstreamAsset) => {
    setEditId(a.id);
    setForm({
      asset_type: a.asset_type,
      asset_name: a.asset_name,
      asset_url: a.asset_url && assetLink(a.asset_url) ? a.asset_url : "",
      owner: a.owner || "",
      notes: a.notes || "",
    });
    setSaveError(null);
    setDialogOpen(true);
  };

  const handleSave = () => {
    const payload = {
      asset_type: form.asset_type,
      asset_name: form.asset_name,
      asset_url: form.asset_url || null,
      owner: form.owner || null,
      notes: form.notes || null,
    };
    if (editId) {
      updateMut.mutate({ id: editId, data: payload });
    } else {
      createMut.mutate(payload as DownstreamAssetCreate);
    }
  };

  const handleDelete = async (a: DownstreamAsset) => {
    const ok = await confirm({
      title: t("impact.deleteConfirmTitle", { name: a.asset_name }),
      message: t("impact.deleteConfirmMessage"),
    });
    if (ok) {
      setDeleteError(null);
      deleteMut.mutate(a.id);
    }
  };

  const summaryText = summary.data
    ? Object.entries(summary.data.by_type)
        .map(([type, count]) =>
          t(`impact.assetCount.${type}`, { count }, "impact.assetCount.other"),
        )
        .join(t("impact.assetCountSeparator"))
    : "";

  return (
    <Box sx={{ p: 2 }}>
      <Typography variant="h6" gutterBottom>
        {t("impact.title")}
      </Typography>

      {summary.data && summary.data.total > 0 && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {summaryText
            ? t("impact.summaryWithBreakdown", { count: summary.data.total, summary: summaryText })
            : t("impact.summaryTotal", { count: summary.data.total })}
        </Alert>
      )}

      <Tabs value={visibleTab} onChange={(_, v) => setTab(v)} sx={{ mb: 2 }}>
        <Tab value="assets" label={t("impact.downstreamAssetsTab")} />
        {canReadAudit && <Tab value="audit" label={t("impact.queryAuditTab")} />}
        {canReadModelPolicy && <Tab value="columns" label={t("impact.columnUsageTab")} />}
      </Tabs>

      {visibleTab === "assets" && (
        <Box>
          {canReadModelPolicy && (
            <Stack direction="row" justifyContent="flex-end" sx={{ mb: 1 }}>
              <Button startIcon={<AddIcon />} variant="contained" size="small" onClick={openCreate}>
                {t("impact.addAssetButton")}
              </Button>
            </Stack>
          )}

          {deleteError && (
            <Alert severity="error" sx={{ mb: 1 }}>
              {deleteError}
            </Alert>
          )}

          {assets.isLoading && <CircularProgress size={24} />}

          {assets.data && assets.data.length === 0 && (
            <Typography color="text.secondary" sx={{ py: 2 }}>
              {t("impact.noAssetsMessage")}
            </Typography>
          )}

          {assets.data && assets.data.length > 0 && (
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>{t("impact.typeHeader")}</TableCell>
                  <TableCell>{t("impact.nameHeader")}</TableCell>
                  <TableCell>{t("impact.ownerHeader")}</TableCell>
                  {canReadModelPolicy && <TableCell>{t("impact.columnsHeader")}</TableCell>}
                  {canReadModelPolicy && <TableCell align="right">{t("impact.actionsHeader")}</TableCell>}
                </TableRow>
              </TableHead>
              <TableBody>
                {assets.data.map((a) => {
                  const href = assetLink(a.asset_url);
                  return (
                    <TableRow key={a.id}>
                      <TableCell>
                        <Chip
                          label={t(ASSET_TYPES.find(({ value }) => value === a.asset_type)?.label ?? "assetType.other")}
                          size="small"
                          color={TYPE_COLORS[a.asset_type] || "default"}
                        />
                      </TableCell>
                      <TableCell>
                        {href ? (
                          <Link
                            href={href}
                            target="_blank"
                            rel="noopener"
                            underline="hover"
                          >
                            {a.asset_name}
                          </Link>
                        ) : (
                          a.asset_name
                        )}
                      </TableCell>
                      <TableCell>{a.owner || t("common.na")}</TableCell>
                      {canReadModelPolicy && <TableCell>{a.column_ids.length}</TableCell>}
                      {canReadModelPolicy && <TableCell align="right">
                        <Tooltip title={t("impact.editTooltip")}>
                          <IconButton size="small" onClick={() => openEdit(a)}>
                            <EditIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                        <Tooltip title={t("impact.deleteTooltip")}>
                          <IconButton
                            size="small"
                            onClick={() => handleDelete(a)}
                          >
                            <DeleteIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                      </TableCell>}
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </Box>
      )}

      {visibleTab === "audit" && (
        <Box>
          <Stack direction="row" justifyContent="flex-end" sx={{ mb: 1 }}>
            <Button
              startIcon={<SearchIcon />}
              variant="contained"
              size="small"
              onClick={() => scanMut.mutate()}
              disabled={scanMut.isPending}
            >
              {scanMut.isPending ? t("impact.scanningButton") : t("impact.runScanButton")}
            </Button>
          </Stack>

          {scanError && (
            <Alert severity="error" sx={{ mb: 1 }}>
              {scanError}
            </Alert>
          )}

          {scanMut.isSuccess && (
            <Alert
              severity={
                scanMut.data.logs_scanned === 0 || scanMut.data.tables_matched === 0
                  ? "info"
                  : "success"
              }
              sx={{ mb: 1 }}
            >
              {(() => {
                // The scan is incremental: it resumes from the newest usage it
                // already recorded. Reporting "0 tables checked" when there was
                // simply nothing new reads as "this model is unused", which is
                // the opposite of the question the panel answers.
                if (scanMut.data.logs_scanned === 0) {
                  return t("impact.scanCompleteNothingNew");
                }
                // Rows were read but none touched this model. Saying
                // "0 tables checked" implies the model is unused; the truth is
                // that the traffic in that window belongs to something else.
                const { logs_scanned, tables_matched, references_upserted, more_remaining } = scanMut.data;
                const done = tables_matched === 0
                  ? t("impact.scanCompleteNoMatches", { count: logs_scanned })
                  : t("impact.scanCompleteMessage", {
                      tables: t("impact.tablesChecked", { count: tables_matched }),
                      references: t("impact.referencesRecorded", { count: references_upserted }),
                    });
                if (!more_remaining) return done;
                return `${done} ${t("impact.scanMoreRemaining", { count: logs_scanned })}`;
              })()}
            </Alert>
          )}

          {queryRefs.isLoading && <CircularProgress size={24} />}
          {queryRefs.isError && <Alert severity="error">{t("impact.referencesUnavailable")}</Alert>}

          {!queryRefs.isError && queryRefs.data && queryRefs.data.length === 0 && (
            <Typography color="text.secondary" sx={{ py: 2 }}>
              {t("impact.noReferencesMessage")}
            </Typography>
          )}

          {queryRefs.data && queryRefs.data.length > 0 && (
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>{t("impact.tableHeader")}</TableCell>
                  <TableCell>{t("impact.userHeader")}</TableCell>
                  <TableCell align="right">{t("impact.hitCountHeader")}</TableCell>
                  <TableCell>{t("impact.lastSeenHeader")}</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {queryRefs.data.map((r) => (
                  <TableRow key={r.id}>
                    <TableCell>{r.queried_table}</TableCell>
                    <TableCell>{r.query_user || t("common.na")}</TableCell>
                    <TableCell align="right">{r.hit_count}</TableCell>
                    <TableCell>
                      {formatDate(r.last_seen_at)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </Box>
      )}

      {visibleTab === "columns" && (
        <Box>
          {!canReadAudit && <Alert severity="info" sx={{ mb: 1 }}>{t("impact.columnUsageOwn")}</Alert>}
          {columnUsage.isLoading && <CircularProgress size={24} />}
          {columnUsage.isError && (
            <Alert severity="error">{t("impact.columnUsageError")}</Alert>
          )}
          {columnUsage.data && (
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
              {t("impact.columnUsageCoverage", {
                parsed: t("impact.parsedLogs", { count: columnUsage.data.total_queries_parsed }),
                skipped: t("impact.skippedLogs", { count: columnUsage.data.total_queries_skipped }),
              })}
            </Typography>
          )}
          {columnUsage.data && columnUsage.data.truncated && (
            <Alert severity="warning" sx={{ mb: 1 }}>
              {t("impact.columnUsageTruncated", {
                examined: String(
                  columnUsage.data.total_queries_parsed +
                    columnUsage.data.total_queries_skipped,
                ),
                available: String(columnUsage.data.logs_available),
              })}
            </Alert>
          )}
          {columnUsage.data && columnUsage.data.columns.length === 0 && (
            <Typography color="text.secondary" sx={{ py: 2 }}>
              {t("impact.noColumnUsageMessage")}
            </Typography>
          )}
          {columnUsage.data && columnUsage.data.columns.length > 0 && (
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>{t("impact.tableHeader")}</TableCell>
                  <TableCell>{t("impact.columnHeader")}</TableCell>
                  <TableCell align="right">{t("impact.queryCountHeader")}</TableCell>
                  <TableCell align="right">{t("impact.referenceCountHeader")}</TableCell>
                  <TableCell>{t("impact.lastSeenHeader")}</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {columnUsage.data.columns.map((column, index) => (
                  <TableRow key={`${column.table_name}:${column.column_name}:${index}`}>
                    <TableCell>
                      {column.ambiguous
                        ? t("impact.ambiguousTable", {
                            tables: column.candidate_tables.join(", "),
                          })
                        : column.table_name}
                    </TableCell>
                    <TableCell>{column.column_name}</TableCell>
                    <TableCell align="right">{column.query_count}</TableCell>
                    <TableCell align="right">{column.hit_count}</TableCell>
                    <TableCell>
                      {column.last_seen_at
                        ? formatDateTime(column.last_seen_at)
                        : t("common.na")}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </Box>
      )}

      {/* Create / Edit dialog */}
      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>
          {editId ? t("impact.editAssetDialogTitle") : t("impact.addAssetDialogTitle")}
        </DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            {saveError && <Alert severity="error">{saveError}</Alert>}
            <FormControl fullWidth size="small">
              <InputLabel>{t("impact.typeFieldLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("impact.typeFieldLabel") }}
                value={form.asset_type}
                label={t("impact.typeFieldLabel")}
                onChange={(e) =>
                  setForm({ ...form, asset_type: e.target.value as AssetType })
                }
              >
                {ASSET_TYPES.map(({ value, label }) => (
                  <MenuItem key={value} value={value}>
                    {t(label)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <TextField
              label={t("impact.nameFieldLabel")}
              size="small"
              fullWidth
              required
              value={form.asset_name}
              onChange={(e) => setForm({ ...form, asset_name: e.target.value })}
            />
            <TextField
              label={t("impact.urlFieldLabel")}
              size="small"
              fullWidth
              value={form.asset_url}
              onChange={(e) => setForm({ ...form, asset_url: e.target.value })}
            />
            <TextField
              label={t("impact.ownerFieldLabel")}
              size="small"
              fullWidth
              value={form.owner}
              onChange={(e) => setForm({ ...form, owner: e.target.value })}
            />
            <ManagedInCatalogNote projectId={projectId} property="owner" />
            <TextField
              label={t("impact.notesFieldLabel")}
              size="small"
              fullWidth
              multiline
              rows={2}
              value={form.notes}
              onChange={(e) => setForm({ ...form, notes: e.target.value })}
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("impact.cancelButton")}</Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={
              !form.asset_name || createMut.isPending || updateMut.isPending
            }
          >
            {editId ? t("impact.updateButton") : t("impact.createButton")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
