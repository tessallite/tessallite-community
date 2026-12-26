import { useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import { formatDate } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  List,
  ListItem,
  ListItemButton,
  ListItemText,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { queryRouterApiClient, savedQueriesApi } from "../../api/client";
import { executeDax, type DaxRowset } from "../../api/xmla";
import { useBuilderWorkingScope, useCompositeOperandDiscovery, useSavedLibraryScope, useSavedQueries } from "../../api/hooks";
import type { SavedQuery, SavedQueryCreate } from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import PersonaPicker from "../Persona/PersonaPicker";
import ModelPersonaPickers from "../Persona/ModelPersonaPickers";
import { extractApiError } from "../../utils/extractApiError";
import { hasBlockingFieldCompatibility } from "./queryFieldCompatibility";
import { useConfirm } from "../Confirm";

function DaxResultsTable({ columns, rows }: DaxRowset) {
  const t = useT();
  const [page, setPage] = useState(0);
  const pageSize = 50;
  const firstRow = page * pageSize;
  return (
    <Box>
      <TableContainer sx={{ maxHeight: 360 }}>
        <Table size="small" stickyHeader>
          <TableHead>
            <TableRow>
              {columns.map((column, i) => <TableCell key={i}>{column}</TableCell>)}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.slice(firstRow, firstRow + pageSize).map((row, i) => (
              <TableRow key={firstRow + i}>
                {row.map((value, j) => <TableCell key={j}>{value}</TableCell>)}
              </TableRow>
            ))}
            {rows.length === 0 && (
              <TableRow><TableCell colSpan={columns.length}>{t("query.noRowsReturned")}</TableCell></TableRow>
            )}
          </TableBody>
        </Table>
      </TableContainer>
      {rows.length > pageSize && (
        <TablePagination
          component="div"
          count={rows.length}
          page={page}
          onPageChange={(_, nextPage) => setPage(nextPage)}
          rowsPerPage={pageSize}
          rowsPerPageOptions={[]}
        />
      )}
    </Box>
  );
}

export default function SavedQueriesPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const openPanel = useBuilderStore((s) => s.openPanel);
  const setPendingSql = useBuilderStore((s) => s.setPendingSql);
  const home = useBuilderWorkingScope(projectId!, modelId!, [], true);
  const operandDiscovery = useCompositeOperandDiscovery(projectId!, modelId!, home, true);
  const working = useBuilderWorkingScope(projectId!, modelId!, operandDiscovery.retainedModelIds, true);
  const libraryScope = useSavedLibraryScope(projectId!, modelId!, working);
  const queries = useSavedQueries(projectId!, modelId!, libraryScope);
  const scoped = !!(working.personaId || working.factGroupId || Object.keys(working.modelPersonas).length || Object.keys(working.modelFactGroups).length);
  const currentScope = useRef({key: libraryScope.contextKey, ready: working.ready, scoped});
  currentScope.current = {key: libraryScope.contextKey, ready: working.ready, scoped};
  const [validatingQueryId, setValidatingQueryId] = useState<string | null>(null);
  useEffect(() => { setValidatingQueryId(null); }, [libraryScope.contextKey]);
  const daxRequest = useRef<AbortController | null>(null);
  const [daxResult, setDaxResult] = useState<{ key: string; name: string; rowsets: DaxRowset[] } | null>(null);
  useEffect(() => {
    setDaxResult(null);
    return () => daxRequest.current?.abort();
  }, [libraryScope.contextKey]);
  const visibleDaxResult = working.ready && daxResult?.key === libraryScope.contextKey ? daxResult : null;

  const [createOpen, setCreateOpen] = useState(false);
  const [editing, setEditing] = useState<{ item: SavedQuery; scopeKey: string } | null>(null);
  const editItem = working.principalReady && editing?.scopeKey === libraryScope.contextKey ? editing.item : null;
  useEffect(() => { setEditing(null); }, [libraryScope.contextKey]);
  const [form, setForm] = useState({
    name: "",
    description: "",
    query_text: "",
    is_shared: false,
  });
  const [error, setError] = useState<string | null>(null);

  const createMutation = useMutation({
    mutationFn: (data: SavedQueryCreate) =>
      savedQueriesApi.create(projectId!, modelId!, data),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["savedQueries", projectId, modelId] });
      setCreateOpen(false);
      setForm({
        name: "",
        description: "",
        query_text: "",
        is_shared: false,
      });
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, ...data }: {
      id: string;
      name?: string;
      description?: string;
      query_text?: string;
      is_shared?: boolean;
    }) =>
      savedQueriesApi.update(projectId!, modelId!, id, data, libraryScope),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["savedQueries", projectId, modelId] });
      setEditing(null);
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      savedQueriesApi.delete(projectId!, modelId!, id, libraryScope),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["savedQueries", projectId, modelId] });
    },
    onError: (err: unknown) => setError(extractApiError(err, t("savedQueries.deleteFailed"))),
  });

  async function handleRun(q: SavedQuery) {
    const key = libraryScope.contextKey;
    if (q.query_type === "dax") {
      if (!working.ready) return;
      daxRequest.current?.abort();
      const request = new AbortController();
      daxRequest.current = request;
      const isCurrent = () =>
        !request.signal.aborted && currentScope.current.key === key && currentScope.current.ready;
      setError(null);
      setValidatingQueryId(q.id);
      try {
        const rowsets = await executeDax(modelId!, q.query_text, libraryScope, request.signal);
        if (isCurrent()) setDaxResult({ key, name: q.name, rowsets });
      } catch (err) {
        if (isCurrent()) setError(extractApiError(err, t("savedQueries.daxRunFailed")));
      } finally {
        if (daxRequest.current === request) daxRequest.current = null;
        if (!request.signal.aborted && currentScope.current.key === key) {
          setValidatingQueryId((id) => id === q.id ? null : id);
        }
      }
      return;
    }
    if (q.query_type !== "sql") {
      setError(t("savedQueries.unsupportedType"));
      return;
    }
    if (scoped && !working.ready) return;
    // Bug-9156: an error from another query is not this query's.
    setError(null);
    setValidatingQueryId(q.id);
    try {
      if (scoped) {
        const verdict = await queryRouterApiClient.validate({
          model_id: modelId!, raw_query: q.query_text, dialect: "postgresql", ...working.request,
        }, working.personaId);
        if (currentScope.current.key !== key || !currentScope.current.ready) return;
        if (verdict?.ok !== true || hasBlockingFieldCompatibility(verdict.field_compatibility))
          throw new Error(verdict?.errors?.join("; ") || t("workingTarget.unavailable"));
      }
      if (currentScope.current.key !== key) return;
      // QueryPanel revalidates before executing; this is not an execution grant.
      setPendingSql(q.query_text);
      openPanel("query");
    } catch (err) {
      if (currentScope.current.key === key) setError(extractApiError(err, t("workingTarget.unavailable")));
    } finally {
      if (currentScope.current.key === key) setValidatingQueryId(null);
    }
  }

  async function handleDelete(q: SavedQuery) {
    const key = libraryScope.contextKey;
    const ok = await confirm({
      title: t("savedQueries.deleteConfirmTitle"),
      message: t("savedQueries.deleteConfirmMessage", { name: q.name }),
    });
    if (ok && currentScope.current.key === key) {
      setError(null);
      deleteMutation.mutate(q.id);
    }
  }

  const items = libraryScope.principalReady && !libraryScope.loading && queries.fetchStatus === "idle" && !queries.isError
    ? queries.data ?? []
    : [];

  return (
    <Stack spacing={2} sx={{ p: 2 }}>
      <Box display="flex" alignItems="center" justifyContent="space-between">
        <Typography variant="h6" fontWeight={600}>
          {t("savedQueries.title")}
        </Typography>
        <Button
          size="small"
          variant="contained"
          startIcon={<AddIcon />}
          onClick={() => {
            setForm({
              name: "",
              description: "",
              query_text: "",
              is_shared: false,
            });
            setError(null);
            createMutation.reset();
            setCreateOpen(true);
          }}
        >
          {t("savedQueries.new")}
        </Button>
      </Box>

      {/* The working persona stays selectable while the library is in use. */}
      <PersonaPicker
        projectId={projectId!}
        modelId={modelId!}
        value={working.personaId}
        onChange={working.setPersonaId}
        factGroupValue={working.factGroupId}
        onFactGroupChange={working.setFactGroupId}
        principalKey={home.scope.principalKey}
        disabled={!home.scope.principalKey}
        forAudience
      />
      {!home.loading && !home.homePersonaReady && (
        <Alert severity="warning">{t("persona.scopeNotReady")}</Alert>
      )}

      {operandDiscovery.foreignModelIds.length > 0 && (
        <ModelPersonaPickers
          projectId={projectId!}
          modelIds={operandDiscovery.foreignModelIds}
          value={operandDiscovery.catalogue.modelPersonas}
          onChange={operandDiscovery.catalogue.setModelPersonas}
          factGroupValue={operandDiscovery.catalogue.modelFactGroups}
          onFactGroupChange={operandDiscovery.catalogue.setModelFactGroups}
          principalKey={home.scope.principalKey}
          disabled={!home.scope.principalKey}
        />
      )}

      {error && (
        <Alert severity="error" onClose={() => setError(null)}>
          {error}
        </Alert>
      )}

      {queries.isError ? (
        <Alert severity="error">
          {extractApiError(queries.error, t("errors.requestFailed"))}
        </Alert>
      ) : !home.loading && !home.homePersonaReady ? null : queries.isLoading ? (
        // The pickers above stay mounted while the library for a new choice loads.
        <Box display="flex" justifyContent="center" py={4}>
          <CircularProgress size={24} />
        </Box>
      ) : items.length === 0 ? (
        <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>
          {t("savedQueries.noQueries")}
        </Typography>
      ) : (
        <List disablePadding>
          {items.map((q) => (
            <ListItem
              key={q.id}
              disablePadding
              secondaryAction={
                <Stack direction="row" spacing={0.5}>
                  <Tooltip title={t(q.query_type === "dax" ? "savedQueries.runDax" : "savedQueries.openInQueryPanel")}>
                    <IconButton size="small" disabled={(q.query_type === "dax" || scoped) && !working.ready || validatingQueryId === q.id} onClick={() => void handleRun(q)}>
                      {q.query_type === "dax" && validatingQueryId === q.id
                        ? <CircularProgress size={16} />
                        : <PlayArrowIcon fontSize="small" />}
                    </IconButton>
                  </Tooltip>
                  <Tooltip title={t(q.query_type === "dax" ? "savedQueries.copyDax" : "savedQueries.copySql")}>
                    <IconButton
                      size="small"
                      onClick={() => navigator.clipboard.writeText(q.query_text)}
                    >
                      <ContentCopyIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                  {q.can_edit !== false && (
                    <Tooltip title={t("common.edit")}>
                      <IconButton
                        size="small"
                        onClick={() => {
                          setError(null);
                          updateMutation.reset();
                          setEditing({ item: q, scopeKey: libraryScope.contextKey });
                          setForm({
                            name: q.name,
                            description: q.description ?? "",
                            query_text: q.query_text,
                            is_shared: q.is_shared,
                          });
                        }}
                      >
                        <EditIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                  {q.can_edit !== false && (
                    <Tooltip title={t("common.delete")}>
                      <IconButton
                        size="small"
                        onClick={() => handleDelete(q)}
                        disabled={deleteMutation.isPending}
                      >
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                </Stack>
              }
            >
              <ListItemButton sx={{ pr: 18 }}>
                <ListItemText
                  primary={
                    <Stack direction="row" spacing={0.75} alignItems="center">
                      <span>{q.name}</span>
                      {q.is_shared && (
                        <Chip
                          size="small"
                          variant="outlined"
                          color="primary"
                          label={t("savedQueries.sharedBadge")}
                          sx={{ height: 18, fontSize: "0.65rem" }}
                        />
                      )}
                    </Stack>
                  }
                  secondary={
                    <>
                      {q.description && (
                        <Typography variant="caption" display="block" color="text.secondary">
                          <bdi>{q.description}</bdi>
                        </Typography>
                      )}
                      <Typography variant="caption" color="text.disabled">
                        {q.query_type.toUpperCase()} &middot; {t("savedQueries.by")} {q.created_by} &middot;{" "}
                        {formatDate(q.updated_at)}
                      </Typography>
                    </>
                  }
                  primaryTypographyProps={{ fontWeight: 500, fontSize: "0.9rem" }}
                />
              </ListItemButton>
            </ListItem>
          ))}
        </List>
      )}

      {visibleDaxResult && (
        <Dialog open onClose={() => setDaxResult(null)} maxWidth="lg" fullWidth>
          <DialogTitle>{visibleDaxResult.name}</DialogTitle>
          <DialogContent dividers>
            <Stack spacing={2}>
              {visibleDaxResult.rowsets.map((rowset, index) => (
                <DaxResultsTable key={index} {...rowset} />
              ))}
            </Stack>
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setDaxResult(null)}>{t("common.close")}</Button>
          </DialogActions>
        </Dialog>
      )}

      {/* Create dialog */}
      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("savedQueries.saveQueryDialogTitle")}</DialogTitle>
        <DialogContent>
          {createMutation.isError && (
            <Alert severity="error">{extractApiError(createMutation.error, t("savedQueries.saveFailed"))}</Alert>
          )}
          <Stack spacing={2} sx={{ mt: 1 }}>
            <TextField
              label={t("savedQueries.nameLabel")}
              size="small"
              fullWidth
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            />
            <TextField
              label={t("savedQueries.descriptionLabel")}
              size="small"
              fullWidth
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
            />
            <TextField
              label={t("savedQueries.sqlLabel")}
              size="small"
              fullWidth
              multiline
              minRows={4}
              maxRows={12}
              value={form.query_text}
              onChange={(e) => setForm((f) => ({ ...f, query_text: e.target.value }))}
              InputProps={{ sx: { fontFamily: "monospace", fontSize: "0.85rem" } }}
            />
            <FormControlLabel
              control={
                <Checkbox
                  checked={form.is_shared}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, is_shared: e.target.checked }))
                  }
                />
              }
              label={t("pivot.shareView")}
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setCreateOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={!form.name.trim() || !form.query_text.trim() || createMutation.isPending}
            onClick={() =>
              createMutation.mutate({
                name: form.name.trim(),
                description: form.description.trim() || undefined,
                query_text: form.query_text.trim(),
                is_shared: form.is_shared,
              })
            }
          >
            {createMutation.isPending ? t("savedQueries.saving") : t("common.save")}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Edit dialog */}
      {editItem && <Dialog open onClose={() => setEditing(null)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("savedQueries.editQueryDialogTitle")}</DialogTitle>
        <DialogContent>
          {updateMutation.isError && (
            <Alert severity="error">{extractApiError(updateMutation.error, t("savedQueries.saveFailed"))}</Alert>
          )}
          <Stack spacing={2} sx={{ mt: 1 }}>
            <TextField
              label={t("savedQueries.nameLabel")}
              size="small"
              fullWidth
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            />
            <TextField
              label={t("savedQueries.descriptionLabel")}
              size="small"
              fullWidth
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
            />
            <TextField
              label={t(editItem.query_type === "dax" ? "savedQueries.daxLabel" : "savedQueries.sqlLabel")}
              size="small"
              fullWidth
              multiline
              minRows={4}
              maxRows={12}
              value={form.query_text}
              onChange={(e) => setForm((f) => ({ ...f, query_text: e.target.value }))}
              InputProps={{ sx: { fontFamily: "monospace", fontSize: "0.85rem" } }}
            />
            {editItem?.is_owner && (
              <FormControlLabel
                control={
                  <Checkbox
                    checked={form.is_shared}
                    onChange={(e) =>
                      setForm((f) => ({ ...f, is_shared: e.target.checked }))
                    }
                  />
                }
                label={t("pivot.shareView")}
              />
            )}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setEditing(null)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={!form.name.trim() || !form.query_text.trim() || updateMutation.isPending}
            onClick={() => {
              if (!editItem) return;
              const queryText = form.query_text.trim();
              updateMutation.mutate({
                id: editItem.id,
                name: form.name.trim(),
                description: form.description.trim() || undefined,
                // Shared SQL can omit the author's comments. Preserve the stored text on metadata edits.
                ...(queryText === editItem.query_text.trim() ? {} : { query_text: queryText }),
                ...(editItem.is_owner ? { is_shared: form.is_shared } : {}),
              });
            }}
          >
            {updateMutation.isPending ? t("savedQueries.saving") : t("savedQueries.update")}
          </Button>
        </DialogActions>
      </Dialog>}
    </Stack>
  );
}
