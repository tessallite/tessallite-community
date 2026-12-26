import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Divider,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import VerifiedIcon from "@mui/icons-material/Verified";
import BlockIcon from "@mui/icons-material/Block";
import HistoryIcon from "@mui/icons-material/History";
import RestoreIcon from "@mui/icons-material/Restore";
import { kpisApi } from "../../api/client";
import type { FieldSurfaceScope, Kpi, VersionEntry } from "../../api/types";
import { useT } from "../../i18n";
import { formatDate } from "../../i18n/dates";
import { extractApiError } from "../../utils/extractApiError";
import EntityImpactSummary from "../Panels/EntityImpactSummary";

type LifecycleAction = "certify" | "deprecate" | "revert";

interface Props {
  kpi: Kpi;
  projectId: string;
  modelId: string;
  canEdit: boolean;
  scope?: FieldSurfaceScope;
  scopeReady: boolean;
  onSaved: () => void;
  onClose: () => void;
}

export default function KpiLifecycle({
  kpi,
  projectId,
  modelId,
  canEdit,
  scope,
  scopeReady,
  onSaved,
  onClose,
}: Props) {
  const t = useT();
  const [history, setHistory] = useState<{ key: string; versions: VersionEntry[] } | null>(null);
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);
  const [pending, setPending] = useState<LifecycleAction | null>(null);
  const key = JSON.stringify([projectId, modelId, kpi.id, scope, scopeReady]);
  const current = useRef({ key, canEdit, scopeReady });
  current.current = { key, canEdit, scopeReady };
  const mounted = useRef(false);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    setHistory(null);
    setFailure(null);
    if (!scopeReady) return;
    let cancelled = false;
    kpisApi.versions(projectId, modelId, kpi.id)
      .then(versions => { if (!cancelled) setHistory({ key, versions }); })
      .catch(() => { if (!cancelled) setHistory({ key, versions: [] }); });
    return () => { cancelled = true; };
  }, [key, scopeReady, projectId, modelId, kpi.id]);

  function isCurrent() {
    return mounted.current && current.current.key === key && current.current.canEdit && current.current.scopeReady;
  }

  async function mutate(action: LifecycleAction, write: () => Promise<unknown>) {
    if (!isCurrent() || pending) return;
    setPending(action);
    setFailure(null);
    try {
      await write();
      onSaved();
      if (isCurrent()) onClose();
    } catch (err) {
      if (isCurrent()) setFailure({ key, message: extractApiError(err, t(`kpis.${action}Failed`)) });
    } finally {
      if (mounted.current) setPending(null);
    }
  }

  function revert(versionNumber: number) {
    void mutate("revert", async () => {
      const scoped = scope && (
        scope.personaId || scope.factGroupId ||
        Object.keys(scope.modelPersonas ?? {}).length || Object.keys(scope.modelFactGroups ?? {}).length
      );
      if (scoped) {
        await kpisApi.revert(projectId, modelId, kpi.id, versionNumber, { ...scope, validateOnly: true });
        if (!isCurrent()) throw new Error(t("workingTarget.changed"));
      }
      await kpisApi.revert(projectId, modelId, kpi.id, versionNumber, ...(scope ? [scope] as const : []));
    });
  }

  if (!scopeReady) return null;

  const versionsLoading = history?.key !== key;
  const versions = history?.key === key ? history.versions : [];
  const error = failure?.key === key ? failure.message : null;

  return (
    <Box>
      <Divider sx={{ mb: 2 }} />
      <Stack direction="row" alignItems="center" spacing={1} mb={1}>
        <HistoryIcon fontSize="small" color="action" />
        <Typography variant="subtitle2">
          {t("kpis.wizard.governanceTitle")}
        </Typography>
      </Stack>

      {(kpi.certification_status === "shared" || kpi.certification_status === "certified") && (
        <EntityImpactSummary
          entityType="kpi"
          entityId={kpi.id}
          entityName={kpi.display_name || kpi.name}
          projectId={projectId}
          modelId={modelId}
        />
      )}

      {canEdit && (
        <Box display="flex" gap={1} mb={2} flexWrap="wrap">
          {kpi.certification_status !== "certified" && (
            <Button
              variant="outlined"
              color="success"
              size="small"
              startIcon={<VerifiedIcon />}
              disabled={pending !== null}
              onClick={() => mutate("certify", () => kpisApi.certify(projectId, modelId, kpi.id))}
            >
              {pending === "certify" ? <CircularProgress size={14} /> : t("kpis.certify")}
            </Button>
          )}
          {kpi.certification_status !== "deprecated" && (
            <Button
              variant="outlined"
              color="warning"
              size="small"
              startIcon={<BlockIcon />}
              disabled={pending !== null}
              onClick={() => mutate("deprecate", () => kpisApi.deprecate(projectId, modelId, kpi.id, { replacement_id: null }))}
            >
              {pending === "deprecate" ? <CircularProgress size={14} /> : t("kpis.deprecate")}
            </Button>
          )}
        </Box>
      )}

      {error && <Alert severity="error" sx={{ mb: 1 }}>{error}</Alert>}

      <Typography variant="subtitle2" mb={1}>
        {t("kpis.versionHistory")}
      </Typography>
      {versionsLoading && <CircularProgress size={20} />}
      {!versionsLoading && versions.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          {t("kpis.noVersions")}
        </Typography>
      )}
      {versions.length > 0 && (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("kpis.versionNumber")}</TableCell>
              <TableCell>{t("kpis.changedBy")}</TableCell>
              <TableCell>{t("kpis.date")}</TableCell>
              <TableCell>{t("kpis.summary")}</TableCell>
              <TableCell />
            </TableRow>
          </TableHead>
          <TableBody>
            {versions.map((v) => (
              <TableRow key={v.id}>
                <TableCell>{v.version_number}</TableCell>
                <TableCell>{v.changed_by ?? "\u2014"}</TableCell>
                <TableCell>
                  <Tooltip title={v.changed_at}>
                    <span>{formatDate(v.changed_at)}</span>
                  </Tooltip>
                </TableCell>
                <TableCell>{v.change_summary ?? "\u2014"}</TableCell>
                <TableCell>
                  {canEdit && (
                    <Button
                      size="small"
                      startIcon={<RestoreIcon />}
                      disabled={pending !== null}
                      onClick={() => revert(v.version_number)}
                    >
                      {t("kpis.revert")}
                    </Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Box>
  );
}
