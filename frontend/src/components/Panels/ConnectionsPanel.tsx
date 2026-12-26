import { useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  IconButton,
  List,
  ListItem,
  ListItemText,
  Tooltip,
  Typography,
} from "@mui/material";
import ConnectionDialog from "./ConnectionDialog";
import AddIcon from "@mui/icons-material/Add";
import CableIcon from "@mui/icons-material/Cable";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import { connectionsApi } from "../../api/client";
import { useConnections } from "../../api/hooks";
import type { Connection, ConnectionCreate } from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import {
  CONN_FIELDS,
  type ConnField,
  buildConnectionDraft,
  buildJsonFromFields,
  getDefaultValues,
  isFieldVisible,
} from "../connectionFields";
import { useConfirm } from "../Confirm";
import { canPerform } from "../../auth/explorerPrivileges";
import { extractApiError } from "../../utils/extractApiError";

type SavedTestResult =
  | { kind: "passed" }
  | { kind: "checks_unfinished" }
  | { kind: "failed"; detail: string };

type BulkTestResult = {
  connectivity: "passed" | "failed";
  behaviour: "measured" | "unfinished" | "not_measured";
  detail?: string;
};

function unmanagedConfig(config: Record<string, unknown>, fields: ConnField[]) {
  const managed = new Set(fields.filter((f) => f.group === "config").map((f) => f.key));
  return Object.fromEntries(Object.entries(config).filter(([key]) => !managed.has(key)));
}

export default function ConnectionsPanel({
  projectId: propProjectId,
}: { projectId?: string } = {}) {
  const { projectId: routeProjectId } = useParams<{ projectId: string }>();
  const projectId = propProjectId ?? routeProjectId;
  const qc = useQueryClient();
  const connections = useConnections(projectId!);
  const t = useT();
  // Bug-5445: connection create/test/edit/delete write credentials and are
  // admin-only on the backend (api/connections.py require_role("admin")). Gate
  // the management controls to admin, mirroring the project-setup-drawer's
  // admin-only Connections section. The list/get view stays visible to modeller
  // (require_role("modeler")) so they can still pick a connection for a source.
  const canManageConnections = canPerform("connection.manage");

  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [connType, setConnType] =
    useState<ConnectionCreate["connection_type"]>("postgresql");
  const [fields, setFields] = useState<Record<string, string>>(
    getDefaultValues(CONN_FIELDS["postgresql"] ?? []),
  );
  const [draftTestResult, setDraftTestResult] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  // Read by async test results, which must only land in the dialog of the
  // connection they were started for (Bug-9156).
  const editingIdRef = useRef<string | null>(null);
  editingIdRef.current = editingId;
  const editSessionGeneration = useRef(0);
  const activeEditSession = useRef(0);
  const [editName, setEditName] = useState("");
  const [editType, setEditType] = useState<string>("postgresql");
  // Type and credential state as loaded: a blank secret may keep the stored
  // value only while the type is unchanged and credentials are stored.
  const [editOrigType, setEditOrigType] = useState<string>("postgresql");
  const [editHasStoredCreds, setEditHasStoredCreds] = useState(false);
  const [storedSqlServer, setStoredSqlServer] = useState<{
    fields: Record<string, string>;
    credentialDriver?: string;
    configDriver?: unknown;
  }>();
  const [editFields, setEditFields] = useState<Record<string, string>>({});
  // Stores config keys present on the loaded connection but not in
  // CONN_FIELDS (e.g. the seed-written "name" tag). The form merges
  // these back into the saved config so editing schema/write_access
  // doesn't wipe them.
  const [editPassthroughConfig, setEditPassthroughConfig] = useState<Record<string, unknown>>({});
  const [editTestResult, setEditTestResult] = useState<string | null>(null);
  const [savedTestResult, setSavedTestResult] = useState<Record<string, SavedTestResult>>({});
  const [bulkTestResults, setBulkTestResults] = useState<Record<string, BulkTestResult>>({});
  const [isBulkTesting, setIsBulkTesting] = useState(false);
  const setGlobalMessage = useBuilderStore((s) => s.setGlobalMessage);

  const CONN_TYPE_KEYS: Record<string, string> = {
    postgresql: "connectionType.postgresql",
    bigquery: "connectionType.bigquery",
    hadoop_spark: "connectionType.hadoopSpark",
    redshift: "connectionType.redshift",
    snowflake: "connectionType.snowflake",
    databricks: "connectionType.databricks",
    sqlserver: "connectionType.sqlserver",
    jdbc: "connectionType.jdbc",
  };
  function connTypeLabel(cType: string) {
    return t(CONN_TYPE_KEYS[cType] ?? cType);
  }

  function resetForm(type: ConnectionCreate["connection_type"]) {
    setName("");
    setConnType(type);
    setFields(getDefaultValues(CONN_FIELDS[type] ?? []));
    setDraftTestResult(null);
  }

  function isValid(): boolean {
    const defs = CONN_FIELDS[connType] ?? [];
    if (!name) return false;
    for (const f of defs) {
      if (!f.required || !isFieldVisible(f, fields)) continue;
      if (!(fields[f.key] ?? f.defaultValue ?? "")) return false;
    }
    return true;
  }

  /** Saving a connection also measures it; the save itself has succeeded. */
  function warnWhenChecksUnfinished(saved: Connection) {
    if (saved.credentials_required) return;
    if (saved.behaviour_measured_at && !saved.behaviour_warnings?.includes("probe_failed")) return;
    setGlobalMessage(t("connections.savedChecksUnfinished"), "warning");
  }

  const create = useMutation({
    mutationFn: () => connectionsApi.create(projectId!, buildConnectionDraft(name, connType, fields)),
    onSuccess: (created) => {
      qc.invalidateQueries({ queryKey: ["connections", projectId] });
      warnWhenChecksUnfinished(created);
      setOpen(false);
      resetForm("postgresql");
    },
  });

  const testDraft = useMutation({
    mutationFn: () => connectionsApi.testDraft(projectId!, buildConnectionDraft(name, connType, fields)),
    onSuccess: (result) => {
      setDraftTestResult(result.ok ? "success" : result.detail ?? "failed");
      setGlobalMessage(
        result.ok ? t("connections.draftTestPassed") : t("connections.draftTestFailed", { detail: result.detail ?? "failed" }),
        result.ok ? "success" : "error",
      );
    },
    onError: (error: unknown) => {
      setDraftTestResult(error instanceof Error ? error.message : "failed");
      setGlobalMessage(
        error instanceof Error ? t("connections.draftTestFailed", { detail: error.message }) : t("connections.draftTestFailed", { detail: "" }),
        "error",
      );
    },
  });

  const testSaved = useMutation({
    mutationFn: (connId: string) => connectionsApi.test(projectId!, connId),
    onSuccess: async (result, connId) => {
      const status: SavedTestResult = !result.ok
        ? { kind: "failed", detail: result.detail ?? "failed" }
        : result.behaviour === "measured"
          ? { kind: "passed" }
          : { kind: "checks_unfinished" };
      setSavedTestResult((prev) => ({ ...prev, [connId]: status }));
      if (status.kind === "passed") {
        setGlobalMessage(t("connections.testPassed"), "success");
      } else if (status.kind === "checks_unfinished") {
        setGlobalMessage(t("connections.checksUnfinished"), "warning");
      } else {
        setGlobalMessage(t("connections.testFailed", { error: status.detail }), "error");
      }
      await qc.invalidateQueries({ queryKey: ["connections", projectId] });
    },
    onError: (error: unknown, connId) => {
      setSavedTestResult((prev) => ({
        ...prev,
        [connId]: { kind: "failed", detail: error instanceof Error ? error.message : "failed" },
      }));
      setGlobalMessage(
        error instanceof Error ? t("connections.testFailed", { error: error.message }) : t("connections.testFailed", { error: "" }),
        "error",
      );
    },
  });

  const unmeasuredConnections = (connections.data ?? []).filter(
    (connection) => !connection.credentials_required && !connection.behaviour_measured_at,
  );

  async function testUnmeasuredConnections() {
    if (
      !projectId || !canManageConnections || isBulkTesting || testSaved.isPending ||
      unmeasuredConnections.length === 0
    ) return;

    setIsBulkTesting(true);
    setBulkTestResults({});
    const candidates = [...unmeasuredConnections];
    setSavedTestResult((prev) => {
      const next = { ...prev };
      for (const connection of candidates) delete next[connection.id];
      return next;
    });
    const results: Record<string, BulkTestResult> = {};
    try {
      for (const connection of candidates) {
        try {
          const result = await connectionsApi.test(projectId, connection.id);
          results[connection.id] = result.ok
            ? { connectivity: "passed", behaviour: result.behaviour === "measured" ? "measured" : "unfinished" }
            : { connectivity: "failed", behaviour: "not_measured", detail: result.detail ?? "failed" };
        } catch (error) {
          results[connection.id] = {
            connectivity: "failed",
            behaviour: "not_measured",
            detail: error instanceof Error ? error.message : "failed",
          };
        }
      }
      await qc.invalidateQueries({ queryKey: ["connections", projectId] });
      setBulkTestResults(results);
      const outcomes = Object.values(results);
      const failed = outcomes.filter((result) => result.connectivity === "failed").length;
      const measured = outcomes.filter((result) => result.behaviour === "measured").length;
      setGlobalMessage(
        t("connections.bulkTestSummary", { reachable: outcomes.length - failed, measured, failed }),
        failed === outcomes.length ? "error" : measured < outcomes.length ? "warning" : "success",
      );
    } finally {
      setIsBulkTesting(false);
    }
  }

  const deleteConn = useMutation({
    // Only reached after the typed-name confirmation in handleDeleteConn.
    mutationFn: (id: string) =>
      connectionsApi.delete(projectId!, id, { confirm: true }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["connections", projectId] }),
    onError: (error: unknown) => {
      // F-014-05: FastAPI nests the structured 409 body under `detail`, so the
      // dependent-models list lives at response.data.detail.dependent_models —
      // reading response.data.dependent_models was one level too shallow and the
      // "used by Sales Model, Finance Model" message never reached the user.
      const detail = (error as {
        response?: { data?: { detail?: { message?: string; dependent_models?: string[] } } };
      })?.response?.data?.detail;
      if (detail?.dependent_models?.length) {
        setGlobalMessage(
          t("connections.cannotDelete", { models: detail.dependent_models.join(", ") }),
          "error",
        );
      } else {
        setGlobalMessage(t("connections.deleteFailed"), "error");
      }
    },
  });

  const confirm = useConfirm();
  async function handleDeleteConn(c: { id: string; display_name: string }) {
    const ok = await confirm({
      mode: "typed-name",
      title: t("connections.deleteTitle"),
      message: (
        <span>
          {t("connections.deleteMessage", { name: c.display_name })}
        </span>
      ),
      confirmText: c.display_name,
      confirmLabel: t("connections.deleteConfirmLabel"),
    });
    if (ok) deleteConn.mutate(c.id);
  }

  function getEditPayload() {
    const defs = CONN_FIELDS[editType] ?? [];
    const payload: {
      display_name: string;
      connection_type?: ConnectionCreate["connection_type"];
      credentials?: Record<string, unknown>;
      config?: Record<string, unknown>;
    } = { display_name: editName };
    // Retain stored types on partial edits, including the legacy JDBC alias.
    // Both Test and Save submit a new connector only when it actually changes.
    if (editType !== editOrigType) {
      payload.connection_type = editType as ConnectionCreate["connection_type"];
    }
    const creds = buildJsonFromFields(defs, editFields, "credentials");
    // Only send config when the connector defines config-group fields,
    // otherwise we would wipe any config the backend already stored.
    // A conversion can make previously unknown keys form fields. An omitted
    // field must keep its destination default even if the old config had a value.
    if (defs.some((f) => f.group === "config")) {
      payload.config = {
        ...unmanagedConfig(editPassthroughConfig, defs),
        ...buildJsonFromFields(defs, editFields, "config"),
      };
      // The executor prefers the credential override. Keep both original
      // locations on unrelated edits, and retire the override on a driver edit.
      if (editType === "sqlserver" && storedSqlServer?.credentialDriver) {
        if (editFields.driver !== storedSqlServer.credentialDriver) {
          creds.driver = "__CLEAR__";
        } else if (storedSqlServer.configDriver === undefined) {
          delete payload.config.driver;
        } else {
          payload.config.driver = storedSqlServer.configDriver;
        }
      }
      // Project ID is edited in credentials; the executor prefers the legacy
      // config coordinate, so it must not override the value being saved/tested.
      if (editType === "bigquery" && "project_id" in creds) {
        delete payload.config.project_id;
      }
    }
    if (Object.keys(creds).length > 0) payload.credentials = creds;
    return payload;
  }

  function openEdit(c: {
    id: string;
    display_name: string;
    connection_type: string;
    config?: Record<string, unknown>;
    credentials_preview?: Record<string, unknown>;
    credentials_required?: boolean;
  }) {
    const type = c.connection_type;
    const defs = CONN_FIELDS[type] ?? [];
    const initial: Record<string, string> = {};
    const merged = { ...(c.credentials_preview ?? {}), ...(c.config ?? {}) };
    for (const f of defs) {
      const v = merged[f.key];
      if (v !== undefined && v !== null) initial[f.key] = String(v);
      else if (f.defaultValue) initial[f.key] = f.defaultValue;
    }
    const credentialDriver = c.credentials_preview?.driver;
    if (type === "sqlserver" && typeof credentialDriver === "string" && credentialDriver) {
      initial.driver = credentialDriver;
    }
    setStoredSqlServer(type === "sqlserver" ? {
      fields: initial,
      credentialDriver: typeof credentialDriver === "string" ? credentialDriver : undefined,
      configDriver: c.config?.driver,
    } : undefined);
    // Capture config keys not represented in the form so we can re-emit
    // them on save (otherwise toggling write_access would wipe them).
    const generation = ++editSessionGeneration.current;
    activeEditSession.current = generation;
    setEditingId(c.id);
    setEditName(c.display_name);
    setEditType(type);
    setEditOrigType(type);
    setEditHasStoredCreds(!c.credentials_required);
    setEditFields(initial);
    setEditPassthroughConfig(unmanagedConfig(c.config ?? {}, defs));
    setEditTestResult(null);
    // Bug-9156: a failed save or a test of the previous connection is not this
    // connection's state.
    updateConn.reset();
    testEdit.reset();
  }

  type EditRequest = {
    projectId: string;
    connectionId: string;
    generation: number;
    payload: ReturnType<typeof getEditPayload>;
  };

  function getEditRequest(connectionId: string): EditRequest {
    // Capture the whole request before React Query can pause or retry it.
    return { projectId: projectId!, connectionId, generation: activeEditSession.current, payload: getEditPayload() };
  }

  const updateConn = useMutation({
    mutationFn: ({ projectId, connectionId, payload }: EditRequest) =>
      connectionsApi.update(projectId, connectionId, payload),
    onSuccess: (saved, { projectId, connectionId, generation }) => {
      qc.invalidateQueries({ queryKey: ["connections", projectId] });
      warnWhenChecksUnfinished(saved);
      // The list's last test result described the credentials just replaced.
      setSavedTestResult((prev) => {
        const next = { ...prev };
        delete next[connectionId];
        return next;
      });
      if (activeEditSession.current === generation) setEditingId(null);
    },
  });
  const saveStatus = isAxiosError(updateConn.error) ? updateConn.error.response?.status : undefined;
  const saveErrorDetail = saveStatus === 409 || saveStatus === 503
    ? extractApiError(updateConn.error, t("connectionDialog.updateFailed"))
    : undefined;

  const testEdit = useMutation({
    mutationFn: ({ projectId, connectionId, payload: p }: EditRequest) => {
      // Bug-11629: test with the connector Save would store, not the old one.
      return connectionsApi.testEdit(projectId, connectionId, {
        connection_type: p.connection_type,
        credentials: p.credentials,
        config: p.config,
      });
    },
    onSuccess: (result, { connectionId, generation }) => {
      if (connectionId !== editingIdRef.current || generation !== activeEditSession.current) return;
      setEditTestResult(result.ok ? "success" : result.detail ?? "failed");
      // F-014-12: reuse the existing connections.testFailed key instead of a
      // hardcoded English "Test failed:" string so the edit-test path is
      // localised like the create/saved-connection handlers.
      setGlobalMessage(
        result.ok
          ? t("connections.testPassed")
          : t("connections.testFailed", { error: result.detail ?? "failed" }),
        result.ok ? "success" : "error",
      );
    },
    onError: (error: unknown, { connectionId, generation }) => {
      if (connectionId !== editingIdRef.current || generation !== activeEditSession.current) return;
      setEditTestResult(error instanceof Error ? error.message : "failed");
      setGlobalMessage(
        t("connections.testFailed", { error: error instanceof Error ? error.message : "" }),
        "error",
      );
    },
  });

  return (
    <Box>
      <Box display="flex" mb={1.5}>
        <Typography variant="subtitle2" fontWeight={700} flexGrow={1}>
          {t("connections.title")}
        </Typography>
        {canManageConnections && (
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            onClick={() => {
              resetForm("postgresql");
              setOpen(true);
            }}
          >
            {t("connections.add")}
          </Button>
        )}
      </Box>

      {canManageConnections && unmeasuredConnections.length > 0 && (
        <Button
          size="small"
          variant="outlined"
          startIcon={isBulkTesting ? <CircularProgress size={16} /> : <PlayArrowIcon />}
          disabled={isBulkTesting || testSaved.isPending || connections.isFetching}
          onClick={testUnmeasuredConnections}
          aria-busy={isBulkTesting}
          sx={{ mb: 1 }}
        >
          {isBulkTesting
            ? t("connections.testingUnmeasured")
            : t("connections.testUnmeasured", { count: unmeasuredConnections.length })}
        </Button>
      )}

      {connections.isLoading ? (
        <CircularProgress size={20} />
      ) : connections.isError ? (
        <Alert severity="error" action={<Button color="inherit" onClick={() => void connections.refetch()}>{t("common.retry")}</Button>}>
          {t("connections.loadFailed")}
        </Alert>
      ) : (
        <List dense disablePadding>
          {connections.data?.map((c) => (
            <Box key={c.id}>
            <ListItem
              sx={{ py: 0.5 }}
              secondaryAction={
                canManageConnections ? (
                  <Box>
                    <Tooltip title={t("connections.edit")}>
                      <IconButton size="small" onClick={() => openEdit(c)}>
                        <EditIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                    <Tooltip title={t("connections.test")}>
                      <IconButton
                        size="small"
                        disabled={isBulkTesting || testSaved.isPending}
                        onClick={() => {
                          setBulkTestResults((prev) => {
                            const next = { ...prev };
                            delete next[c.id];
                            return next;
                          });
                          testSaved.mutate(c.id);
                        }}
                      >
                        <PlayArrowIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                    <Tooltip title={t("common.delete")}>
                      <IconButton size="small" onClick={() => handleDeleteConn(c)}>
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </Box>
                ) : null
              }
            >
              <CableIcon fontSize="small" sx={{ mr: 0.5, color: "text.secondary" }} />
              <ListItemText
                primary={c.display_name}
                secondary={
                  c.credentials_required && !savedTestResult[c.id]
                    ? t("connections.credentialsRequired", { type: connTypeLabel(c.connection_type) })
                    : savedConnectionTestLabel(
                        savedTestResult[c.id],
                        connTypeLabel(c.connection_type),
                        t,
                      )
                }
                primaryTypographyProps={{ variant: "body2" }}
                secondaryTypographyProps={{
                  variant: "caption",
                  color:
                    savedTestResult[c.id]?.kind === "failed" ||
                    (c.credentials_required && !savedTestResult[c.id])
                      ? "error.main"
                      : savedTestResult[c.id]?.kind === "checks_unfinished"
                        ? "warning.main"
                        : "text.secondary",
                }}
              />
            </ListItem>
            <ConnectionBehaviour connection={c} t={t} />
            {bulkTestResults[c.id] && (
              <ConnectionBulkTestResult result={bulkTestResults[c.id]} t={t} />
            )}
            </Box>
          ))}
          {connections.data?.length === 0 && (
            <Typography variant="body2" color="text.secondary">
              {t("connections.none")}
            </Typography>
          )}
        </List>
      )}

      {canManageConnections && (
        <>
      <ConnectionDialog
        open={open}
        mode="create"
        name={name}
        onNameChange={setName}
        connType={connType}
        onConnTypeChange={(t) => { resetForm(t); setConnType(t); }}
        fields={fields}
        onFieldChange={(k, v) => setFields((prev) => ({ ...prev, [k]: v }))}
        testResult={draftTestResult}
        isError={create.isError}
        isSaving={create.isPending}
        isTesting={testDraft.isPending}
        onTest={() => testDraft.mutate()}
        onSave={() => create.mutate()}
        onClose={() => setOpen(false)}
      />

      <ConnectionDialog
        open={!!editingId}
        mode="edit"
        name={editName}
        onNameChange={setEditName}
        connType={editType}
        onConnTypeChange={(v) => {
          setEditType(v);
          setEditFields(v === "sqlserver" && storedSqlServer ? storedSqlServer.fields : {});
        }}
        fields={editFields}
        onFieldChange={(k, v) => setEditFields((prev) => ({ ...prev, [k]: v }))}
        testResult={editTestResult}
        isError={updateConn.isError}
        errorDetail={saveErrorDetail}
        isSaving={updateConn.isPending}
        isTesting={testEdit.isPending}
        onTest={() => { if (editingId) testEdit.mutate(getEditRequest(editingId)); }}
        onSave={() => { if (editingId) updateConn.mutate(getEditRequest(editingId)); }}
        onClose={() => { activeEditSession.current = ++editSessionGeneration.current; setEditingId(null); }}
        passwordHint={editType === editOrigType && editHasStoredCreds}
        keepStoredSecrets={editType === editOrigType && editHasStoredCreds}
      />
        </>
      )}

    </Box>
  );
}


/** Constitution 4.17: what the behaviour probes measured on this connection. */
function ConnectionBehaviour({
  connection,
  t,
}: {
  connection: { credentials_required?: boolean; behaviour_measured_at?: string | null; behaviour_warnings?: string[] };
  t: ReturnType<typeof useT>;
}) {
  if (connection.credentials_required) return null;
  if (!connection.behaviour_measured_at) {
    return (
      <Typography variant="caption" color="text.secondary" display="block" sx={{ pl: 3.5, pb: 0.5 }}>
        {t("connections.behaviourNotMeasured")}
      </Typography>
    );
  }
  const warnings = connection.behaviour_warnings ?? [];
  return (
    <>
      <Typography variant="caption" color="text.secondary" display="block" sx={{ pl: 3.5, pb: 0.5 }}>
        {t("connections.behaviourMeasured", { when: formatDateTime(connection.behaviour_measured_at) })}
      </Typography>
      {warnings.length > 0 && (
        <Alert severity="warning" sx={{ ml: 3.5, mb: 0.5, py: 0 }}>
          {warnings.map((w) => (
            <Typography key={w} variant="caption" display="block">{t(`connections.behaviour.${w}`)}</Typography>
          ))}
          <Typography variant="caption" display="block">{t("connections.behaviourWarningLead")}</Typography>
        </Alert>
      )}
    </>
  );
}

function ConnectionBulkTestResult({ result, t }: {
  result: BulkTestResult;
  t: ReturnType<typeof useT>;
}) {
  return (
    <Box sx={{ pl: 3.5, pb: 0.5 }}>
      <Typography
        variant="caption"
        display="block"
        color={result.connectivity === "passed" ? "success.main" : "error.main"}
      >
        {t(result.connectivity === "passed"
          ? "connections.bulkTestConnectivityPassed"
          : "connections.bulkTestConnectivityFailed")}
      </Typography>
      {result.connectivity === "failed" && result.detail && (
        <Typography variant="caption" display="block" color="error.main">
          {t("connections.bulkTestConnectivityFailureDetail", { error: result.detail })}
        </Typography>
      )}
      <Typography
        variant="caption"
        display="block"
        color={result.behaviour === "measured" ? "text.secondary" : "warning.main"}
      >
        {t(result.behaviour === "measured"
          ? "connections.bulkTestBehaviourMeasured"
          : result.behaviour === "not_measured"
            ? "connections.bulkTestBehaviourNotMeasured"
            : "connections.checksUnfinished")}
      </Typography>
    </Box>
  );
}

function savedConnectionTestLabel(
  result: SavedTestResult | undefined,
  connectionType: string,
  t: ReturnType<typeof useT>,
): string {
  if (!result) return connectionType;
  switch (result.kind) {
    case "passed":
      return t("connections.testStatusPassed", { type: connectionType });
    case "checks_unfinished":
      return t("connections.testStatusChecksUnfinished", { type: connectionType });
    case "failed":
      return t("connections.testStatusFailed", { type: connectionType, result: result.detail });
  }
}
