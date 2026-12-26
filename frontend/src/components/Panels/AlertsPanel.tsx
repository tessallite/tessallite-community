import { useConfirm } from "../Confirm";
import { useCallback, useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  Switch,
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
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/DeleteOutline";
import EditIcon from "@mui/icons-material/EditOutlined";
import SendIcon from "@mui/icons-material/Send";
import { notificationsApi } from "../../api/client";
import type {
  EventTypeOption,
  NotificationDelivery,
  NotificationRoute,
  NotificationRouteCreate,
} from "../../api/types";
import HelpIconButton from "../HelpIconButton";

const CHANNEL_TYPES = [
  { value: "email" },
  { value: "in_app" },
];

type RouteDialog =
  | { kind: "new" }
  | { kind: "edit"; route: NotificationRoute }
  | null;

export default function AlertsPanel({ scope = "project" }: { scope?: "project" | "tenant" }) {
  const t = useT();
  const { projectId } = useParams<{ projectId: string }>();
  const tenantScope = scope === "tenant";
  const routeKey = tenantScope ? "tenant" : projectId;
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [dialog, setDialog] = useState<RouteDialog>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<{
    id: string;
    ok: boolean;
    message: string;
  } | null>(null);

  const routes = useQuery({
    queryKey: ["notification-routes", routeKey],
    queryFn: () => tenantScope ? notificationsApi.tenantList() : notificationsApi.list(projectId!),
    enabled: tenantScope || Boolean(projectId),
  });

  // Single source of truth: the event vocabulary comes from the backend so
  // the picker can never offer an event the dispatcher would reject (422).
  const eventTypesQuery = useQuery({
    queryKey: ["notification-event-types", routeKey],
    queryFn: () => tenantScope ? notificationsApi.tenantEventTypes() : notificationsApi.eventTypes(projectId!),
    enabled: tenantScope || Boolean(projectId),
  });
  const eventTypes = eventTypesQuery.data ?? [];

  // Bug-10446: in-app alerts are delivery records; tenant admins see the
  // tenant-wide ones (e.g. Core restarted) and what tenant routes sent.
  const deliveries = useQuery({
    queryKey: ["notification-deliveries", routeKey],
    queryFn: () =>
      tenantScope ? notificationsApi.tenantDeliveries() : notificationsApi.deliveries(projectId!),
    enabled: tenantScope || Boolean(projectId),
  });

  const toggleEnabled = useMutation({
    mutationFn: ({
      routeId,
      enabled,
    }: {
      routeId: string;
      enabled: boolean;
    }) => tenantScope ? notificationsApi.tenantUpdate(routeId, { enabled }) : notificationsApi.update(projectId!, routeId, { enabled }),
    onSuccess: () =>
      qc.invalidateQueries({
        queryKey: ["notification-routes", routeKey],
      }),
  });

  const deleteRoute = useMutation({
    mutationFn: (routeId: string) =>
      tenantScope ? notificationsApi.tenantRemove(routeId) : notificationsApi.remove(projectId!, routeId),
    onSuccess: () =>
      qc.invalidateQueries({
        queryKey: ["notification-routes", routeKey],
      }),
  });

  const handleTest = useCallback(
    async (route: NotificationRoute) => {
      setTestingId(route.id);
      setTestResult(null);
      try {
        if (tenantScope) await notificationsApi.tenantTestRoute(route.id);
        else await notificationsApi.testRoute(projectId!, route.id);
        setTestResult({ id: route.id, ok: true, message: t("alerts.testSent") });
        qc.invalidateQueries({ queryKey: ["notification-deliveries", routeKey] });
      } catch (err: unknown) {
        const detail = (err as { response?: { data?: { detail?: string } } })
          ?.response?.data?.detail;
        setTestResult({
          id: route.id,
          ok: false,
          message: detail ?? t("alerts.testFailed"),
        });
      } finally {
        setTestingId(null);
      }
    },
    [projectId, qc, routeKey, t, tenantScope],
  );

  const eventLabel = (val: string) => {
    const key = `alerts.eventType.${val}`;
    const translated = t(key);
    return translated === key ? eventTypes.find((e) => e.value === val)?.label ?? val : translated;
  };
  const channelLabel = (val: string) => t(`alerts.channel.${val}`);

  function channelTarget(route: NotificationRoute): string {
    if (route.channel_type === "email") {
      const recipients = route.channel_config?.recipients;
      if (Array.isArray(recipients)) return recipients.join(", ");
      return "";
    }
    if (route.channel_type === "in_app") return t("alerts.inAppTarget");
    return "";
  }

  return (
    <Box>
      <Box
        display="flex"
        alignItems="center"
        mb={1.5}
        gap={1}
      >
        <Typography variant="subtitle2" fontWeight={600} sx={{ mr: "auto" }}>
          {t("alerts.configurationTitle")}
        </Typography>
        <HelpIconButton href="/help/admin/alert-configuration.html" />
        <Button
          size="small"
          variant="contained"
          startIcon={<AddIcon fontSize="small" />}
          onClick={() => setDialog({ kind: "new" })}
        >
          {t("alerts.addRoute")}
        </Button>
      </Box>

      {routes.isLoading && (
        <Box sx={{ p: 2 }}>
          <CircularProgress size={18} />
        </Box>
      )}

      {toggleEnabled.isError && <Alert severity="error" onClose={() => toggleEnabled.reset()}>{t("alerts.toggleFailed")}</Alert>}
      {deleteRoute.isError && <Alert severity="error" onClose={() => deleteRoute.reset()}>{t("alerts.deleteFailed")}</Alert>}
      {(routes.error || eventTypesQuery.isError) && (
        <Alert severity="error" sx={{ mb: 1 }}>
          {t("alerts.failedToLoad")}
        </Alert>
      )}

      {!routes.isLoading && !routes.error && (routes.data ?? []).length === 0 && (
        <Alert severity="info" sx={{ mb: 1 }}>
          {t("alerts.noRoutesConfigured")}
        </Alert>
      )}

      {(routes.data ?? []).length > 0 && (
        <TableContainer>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell sx={{ fontWeight: 700, fontSize: 12 }}>{t("alerts.eventHeader")}</TableCell>
                <TableCell sx={{ fontWeight: 700, fontSize: 12 }}>{t("alerts.channelHeader")}</TableCell>
                <TableCell sx={{ fontWeight: 700, fontSize: 12 }}>{t("alerts.targetHeader")}</TableCell>
                <TableCell sx={{ fontWeight: 700, fontSize: 12 }} align="center">
                  {t("alerts.enabledHeader")}
                </TableCell>
                <TableCell sx={{ fontWeight: 700, fontSize: 12 }} align="right">
                  {t("alerts.actionsHeader")}
                </TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {(routes.data ?? []).map((route) => (
                <TableRow
                  key={route.id}
                >
                  <TableCell sx={{ fontSize: 12 }}>
                    {eventLabel(route.event_type)}
                  </TableCell>
                  <TableCell sx={{ fontSize: 12 }}>
                    {channelLabel(route.channel_type)}
                  </TableCell>
                  <TableCell sx={{ fontSize: 12 }}>
                    {channelTarget(route)}
                  </TableCell>
                  <TableCell align="center">
                    <Switch
                      size="small"
                      checked={route.enabled}
                      onChange={(_e, checked) =>
                        toggleEnabled.mutate({
                          routeId: route.id,
                          enabled: checked,
                        })
                      }
                    />
                  </TableCell>
                  <TableCell align="right">
                    <Box
                      sx={{ display: "inline-flex", gap: 0.25 }}
                    >
                      <Tooltip title={t("alerts.sendTestAlert")}>
                        <span>
                          <IconButton
                            size="small"
                            aria-label={t("alerts.sendTestAlert")}
                            onClick={() => handleTest(route)}
                            disabled={testingId === route.id}
                          >
                            {testingId === route.id ? (
                              <CircularProgress size={14} />
                            ) : (
                              <SendIcon sx={{ fontSize: 16 }} />
                            )}
                          </IconButton>
                        </span>
                      </Tooltip>
                      <Tooltip title={t("alerts.editRoute")}>
                        <IconButton
                          size="small"
                          onClick={() => setDialog({ kind: "edit", route })}
                        >
                          <EditIcon sx={{ fontSize: 16 }} />
                        </IconButton>
                      </Tooltip>
                      <Tooltip title={t("alerts.deleteRoute")}>
                        <IconButton
                          size="small"
                          disabled={deleteRoute.isPending}
                          onClick={async () => {
                            if (await confirm({ title: t("alerts.deleteRoute"), message: t("alerts.deleteConfirm") })) {
                              deleteRoute.mutate(route.id);
                            }
                          }}
                        >
                          <DeleteIcon sx={{ fontSize: 16 }} />
                        </IconButton>
                      </Tooltip>
                    </Box>
                    {testResult?.id === route.id && (
                      <Typography
                        variant="caption"
                        color={testResult.ok ? "success.main" : "error.main"}
                        sx={{ display: "block", mt: 0.25 }}
                      >
                        {testResult.message}
                      </Typography>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Typography variant="subtitle2" sx={{ mt: 3, mb: 1 }}>
        {t("alerts.deliveriesTitle")}
      </Typography>
      {deliveries.isError ? (
        <Alert severity="error">{t("alerts.failedToLoad")}</Alert>
      ) : deliveries.isLoading ? <CircularProgress size={18} /> : !deliveries.data?.length ? (
        <Typography variant="body2" color="text.secondary">
          {t("alerts.deliveriesEmpty")}
        </Typography>
      ) : (
        <TableContainer>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("alerts.eventTypeLabel")}</TableCell>
                <TableCell>{t("alerts.channelHeader")}</TableCell>
                <TableCell>{t("alerts.deliveriesAlert")}</TableCell>
                <TableCell>{t("alerts.deliveriesStatus")}</TableCell>
                <TableCell>{t("alerts.deliveriesWhen")}</TableCell>
                <TableCell>{t("alerts.deliveriesError")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {(deliveries.data as NotificationDelivery[]).map((d) => (
                <TableRow key={d.id}>
                  <TableCell>{eventLabel(d.event_type)}</TableCell>
                  <TableCell>{t(`alerts.channel.${d.channel_type}`)}</TableCell>
                  <TableCell>
                    {d.subject ?? "—"}
                    {d.message && d.message !== d.subject && (
                      <Typography variant="caption" color="text.secondary" sx={{ display: "block" }}>
                        {d.message}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>{d.status}</TableCell>
                  <TableCell>{d.created_at ? formatDateTime(d.created_at) : "—"}</TableCell>
                  <TableCell>{d.error_message ?? "—"}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
      </TableContainer>
      )}

      <RouteDialogForm
        dialog={dialog}
        projectId={projectId!}
        tenantScope={tenantScope}
        eventTypes={eventTypes}
        onClose={() => setDialog(null)}
        onSaved={() => {
          setDialog(null);
          qc.invalidateQueries({
            queryKey: ["notification-routes", routeKey],
          });
        }}
      />
    </Box>
  );
}

function RouteDialogForm({
  dialog,
  projectId,
  tenantScope,
  eventTypes,
  onClose,
  onSaved,
}: {
  dialog: RouteDialog;
  projectId: string;
  tenantScope: boolean;
  eventTypes: EventTypeOption[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const t = useT();
  const [eventType, setEventType] = useState("");
  const [channelType, setChannelType] = useState("email");
  const [recipients, setRecipients] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setError(null);
    if (dialog?.kind === "edit") {
      const r = dialog.route;
      setEventType(r.event_type);
      setChannelType(r.channel_type);
      setEnabled(r.enabled);
      const list = r.channel_config?.recipients;
      setRecipients(Array.isArray(list) ? list.join(", ") : "");
    } else if (dialog?.kind === "new") {
      setEventType("");
      setChannelType("email");
      setRecipients("");
      setEnabled(true);
    }
  }, [dialog]);

  const save = useMutation({
    mutationFn: async () => {
      const channelConfig: Record<string, unknown> =
        channelType === "email"
          ? {
              recipients: recipients
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean),
            }
          : {};

      const body: NotificationRouteCreate = {
        event_type: eventType,
        channel_type: channelType,
        channel_config: channelConfig,
        enabled,
      };

      if (dialog?.kind === "edit") {
        if (tenantScope) await notificationsApi.tenantUpdate(dialog.route.id, body);
        else await notificationsApi.update(projectId, dialog.route.id, body);
      } else {
        if (tenantScope) await notificationsApi.tenantCreate(body);
        else await notificationsApi.create(projectId, body);
      }
    },
    onSuccess: onSaved,
    onError: (err: unknown) => {
      const detail = (err as { response?: { data?: { detail?: string } } })
        ?.response?.data?.detail;
      setError(detail ?? (err instanceof Error ? err.message : t("alerts.saveFailed")));
    },
  });

  const isEdit = dialog?.kind === "edit";

  const isValid =
    eventType !== "" &&
    channelType !== "" &&
    (channelType !== "email" || recipients.trim().length > 0);

  return (
    <Dialog open={dialog !== null} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{isEdit ? t("alerts.editAlertRouteTitle") : t("alerts.newAlertRouteTitle")}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ mt: 1 }}>
          <FormControl fullWidth size="small">
            <InputLabel id="alert-event-type-label">{t("alerts.eventTypeLabel")}</InputLabel>
            <Select
              labelId="alert-event-type-label"
              value={eventType}
              label={t("alerts.eventTypeLabel")}
              onChange={(e) => setEventType(e.target.value)}
            >
              {eventTypes.map((et) => {
                const i18nKey = `alerts.eventType.${et.value}`;
                const translated = t(i18nKey);
                return (
                  <MenuItem key={et.value} value={et.value}>
                    {translated === i18nKey ? et.label : translated}
                  </MenuItem>
                );
              })}
            </Select>
          </FormControl>

          <FormControl fullWidth size="small">
            <InputLabel id="alert-channel-label">{t("alerts.channelLabel")}</InputLabel>
            <Select
              labelId="alert-channel-label"
              value={channelType}
              label={t("alerts.channelLabel")}
              onChange={(e) => setChannelType(e.target.value)}
            >
              {CHANNEL_TYPES.map((ct) => (
                <MenuItem key={ct.value} value={ct.value}>
                  {t(`alerts.channel.${ct.value}`)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          {channelType === "email" && (
            <TextField
              label={t("alerts.recipientsLabel")}
              size="small"
              fullWidth
              value={recipients}
              onChange={(e) => setRecipients(e.target.value)}
              helperText={t("alerts.recipientsHelperText")}
            />
          )}

          {channelType === "in_app" && (
            <Typography variant="body2" color="text.secondary">
              {t("alerts.inAppHelperText")}
            </Typography>
          )}

          <Stack direction="row" alignItems="center" spacing={1}>
            <Switch
              size="small"
              checked={enabled}
              onChange={(_e, checked) => setEnabled(checked)}
            />
            <Typography variant="body2">
              {enabled ? t("alerts.enabledStatus") : t("alerts.disabledStatus")}
            </Typography>
          </Stack>
        </Stack>

        {error && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>{t("alerts.cancel")}</Button>
        <Button
          variant="contained"
          disabled={!isValid || save.isPending}
          onClick={() => save.mutate()}
        >
          {save.isPending ? (
            <CircularProgress size={16} />
          ) : isEdit ? (
            t("alerts.save")
          ) : (
            t("alerts.create")
          )}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
