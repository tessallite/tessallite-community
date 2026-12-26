import { useMemo } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
} from "@mui/material";
import { tenantAuditSettingsApi } from "../../api/client";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";
import SettingFieldRenderer from "./SettingFieldRenderer";
import { useFreshSettingsQuery } from "./useFreshSettingsQuery";

type Props = {
  tenantId: string;
  tenantName: string;
  onClose: () => void;
};

export default function TenantAuditSettingsDialog({ tenantId, tenantName, onClose }: Props) {
  const t = useT();
  const client = useQueryClient();
  const queryKey = useMemo(() => ["tenant-audit-settings", tenantId], [tenantId]);
  const { query: settings, ready, isWriteBlocked } = useFreshSettingsQuery(
    queryKey,
    (signal) => tenantAuditSettingsApi.list(tenantId, signal),
  );
  const write = useMutation({
    mutationKey: queryKey,
    mutationFn: ({ key, value }: { key: string; value: unknown }) =>
      tenantAuditSettingsApi.put(tenantId, key, value),
    onSuccess: () => client.invalidateQueries({ queryKey }),
  });

  return (
    <Dialog
      open
      fullWidth
      maxWidth="md"
      aria-labelledby="tenant-audit-settings-title"
      onClose={() => { if (!write.isPending) onClose(); }}
    >
      <DialogTitle id="tenant-audit-settings-title">
        {t("systemAdmin.auditSettingsFor", { tenant: tenantName })}
      </DialogTitle>
      <DialogContent dividers>
        {!ready && settings.isFetching && <CircularProgress size={24} />}
        {settings.isError && (
          <Alert
            severity="error"
            action={
              <Button color="inherit" onClick={() => void settings.refetch()}>
                {t("common.retry")}
              </Button>
            }
          >
            {t("settings.failedToLoad", { message: settings.error.message })}
          </Alert>
        )}
        {ready && settings.data?.map((item) => (
          <SettingFieldRenderer
            key={item.key}
            item={item}
            saving={write.isPending}
            isWriteBlocked={isWriteBlocked}
            onSave={async (value) => {
              try {
                await write.mutateAsync({ key: item.key, value });
              } catch (error) {
                throw new Error(extractApiError(error, t("systemAdmin.auditSettingsSaveFailed")));
              }
            }}
          />
        ))}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={write.isPending}>{t("common.close")}</Button>
      </DialogActions>
    </Dialog>
  );
}
