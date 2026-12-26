import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Box, Button, CircularProgress, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { embedTokensApi } from "../../api/client";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { useConfirm } from "../Confirm";
import IssueEmbedToken from "./IssueEmbedToken";

function timestamp(value?: string | null) {
  return value && Number.isFinite(Date.parse(value)) ? formatDateTime(value) : "—";
}

export default function EmbedTokensPanel({ systemTenant }: { systemTenant?: string }) {
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [issuing, setIssuing] = useState(false);
  const tenantId = systemTenant ?? safeLocalGet("tenant_id", "");
  const queryKey = ["embed-tokens", tenantId];
  const listQ = useQuery({
    queryKey,
    queryFn: () => embedTokensApi.list(systemTenant),
  });
  const refresh = () => qc.invalidateQueries({ queryKey });
  const revokeMut = useMutation({
    mutationFn: (jti: string) => embedTokensApi.revoke(jti),
    onSuccess: refresh,
  });

  // Update the state at the next expiry even while the inventory stays open.
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const next = listQ.data?.reduce((earliest, row) => {
      const expiry = Date.parse(row.expires_at ?? "");
      return !row.revoked_at && expiry > now ? Math.min(earliest, expiry) : earliest;
    }, Infinity);
    if (!next || !Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setNow(Date.now()), Math.min(next - Date.now(), 2147483647));
    return () => window.clearTimeout(timer);
  }, [listQ.data, now]);

  function scope(ids?: string[] | null, names?: (string | null)[]) {
    return ids?.map((_, i) => names?.[i] || t("embedTokens.unavailable")).join(", ") ?? t("embedTokens.all");
  }

  if (listQ.isLoading) return <CircularProgress size={24} />;
  if (listQ.isError && !issuing) return <Alert severity="error">{t("embedTokens.loadFailed")}</Alert>;
  const rows = listQ.data ?? [];

  return (
    <Box sx={{ py: 2 }}>
      <Typography variant="h6">{t("embedTokens.title")}</Typography>
      {!systemTenant && <>
        <Typography variant="body2" sx={{ mb: 2 }}>{t("embedTokens.help")}</Typography>
        <Button onClick={() => setIssuing(true)}>{t("embedTokens.issue")}</Button>
        {issuing && <IssueEmbedToken tenantId={tenantId} onClose={() => setIssuing(false)} onIssued={refresh} />}
      </>}
      {revokeMut.isError && <Alert severity="error">{t("embedTokens.revokeFailed")}</Alert>}
      {!rows.length ? <Typography>{t("embedTokens.empty")}</Typography> : (
        <TableContainer>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("embedTokens.user")}</TableCell>
                <TableCell>{t("embedTokens.scope")}</TableCell>
                <TableCell>{t("embedTokens.capabilities")}</TableCell>
                <TableCell>{t("embedTokens.issuer")}</TableCell>
                <TableCell>{t("embedTokens.created")}</TableCell>
                <TableCell>{t("embedTokens.expires")}</TableCell>
                <TableCell>{t("embedTokens.status")}</TableCell>
                {!systemTenant && <TableCell>{t("embedTokens.actions")}</TableCell>}
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((row) => {
                const expiry = Date.parse(row.expires_at ?? "");
                const expired = expiry <= Date.now();
                const status = row.revoked_at ? t("embedTokens.revoked") : expired ? t("embedTokens.expired")
                  : !Number.isFinite(expiry) ? t("embedTokens.unknown") : t("embedTokens.active");
                const description = [
                  t("embedTokens.projects", { names: scope(row.project_ids, row.project_names) }),
                  t("embedTokens.models", { names: scope(row.model_ids, row.model_names) }),
                  row.persona_id && t("embedTokens.personaScope", { name: row.persona_name || t("embedTokens.unavailable") }),
                  row.project_persona_id && t("embedTokens.agentScope", { name: row.project_persona_name || t("embedTokens.unavailable") }),
                ].filter(Boolean).join(" · ");
                return (
                  <TableRow key={row.jti}>
                    <TableCell>{row.user_identity}</TableCell>
                    <TableCell>{description}</TableCell>
                    <TableCell>{row.capabilities?.join(", ") || t("embedTokens.none")}</TableCell>
                    <TableCell>{row.actor_email || "—"}</TableCell>
                    <TableCell>{timestamp(row.created_at)}</TableCell>
                    <TableCell>{timestamp(row.expires_at)}</TableCell>
                    <TableCell>{status} {row.revoked_at && timestamp(row.revoked_at)}</TableCell>
                    {!systemTenant && <TableCell>
                      <Button size="small" disabled={Boolean(row.revoked_at) || expired || revokeMut.isPending}
                        onClick={async () => {
                          if (await confirm({
                            title: t("embedTokens.confirmTitle"),
                            message: t("embedTokens.confirmMessage", {
                              user: row.user_identity, scope: description, created: timestamp(row.created_at),
                            }),
                            confirmLabel: t("embedTokens.revoke"),
                          })) revokeMut.mutate(row.jti);
                        }}>
                        {t("embedTokens.revoke")}
                      </Button>
                    </TableCell>}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </Box>
  );
}
