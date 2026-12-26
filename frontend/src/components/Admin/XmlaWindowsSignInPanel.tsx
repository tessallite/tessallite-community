import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControlLabel,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { xmlaWindowsAuthApi } from "../../api/client";
import { useSessionGuard } from "../../api/auth";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { extractApiError } from "../../utils/extractApiError";

// Bug-10554: tenant switches for Power BI's Windows sign-in on the XMLA
// endpoint. The deployment-wide switch is a System setting.
export default function XmlaWindowsSignInPanel() {
  const t = useT();
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const tenantId = safeLocalGet("tenant_id", "");
  const queryKey = ["xmla-windows-auth", tenantId];
  const settingsQ = useQuery({
    queryKey,
    queryFn: () => xmlaWindowsAuthApi.get(tenantId),
    enabled: Boolean(tenantId),
  });
  const [accounts, setAccounts] = useState("");
  const [ntlm, setNtlm] = useState(false);
  const [ntlmPassword, setNtlmPassword] = useState(false);
  const [dirty, setDirty] = useState(false);

  useEffect(() => {
    if (settingsQ.data && !dirty) {
      setAccounts(settingsQ.data.delegating_accounts.join(", "));
      setNtlm(settingsQ.data.ntlm_token_fallback);
      setNtlmPassword(settingsQ.data.ntlm_password_sign_in);
    }
  }, [settingsQ.data, dirty]);

  const saveMut = useMutation({
    mutationFn: () =>
      xmlaWindowsAuthApi.update(tenantId, {
        delegating_accounts: accounts
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        ntlm_token_fallback: ntlm,
        ntlm_password_sign_in: ntlmPassword,
      }),
    onSuccess: (data) => {
      if (!isCurrentSession()) return;
      setDirty(false);
      qc.setQueryData(queryKey, data);
    },
  });

  if (!tenantId) return null;

  return (
    <Box sx={{ mt: 4 }}>
      <Typography variant="h6" sx={{ mb: 1 }}>
        {t("xmlaWindows.title")}
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        {t("xmlaWindows.help")}
      </Typography>
      {settingsQ.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("xmlaWindows.loadFailed")}
        </Alert>
      )}
      {settingsQ.data && (
        <Alert severity={settingsQ.data.deployment_enabled ? "info" : "warning"} sx={{ mb: 2 }}>
          {t(settingsQ.data.deployment_enabled ? "xmlaWindows.deploymentEnabled" : "xmlaWindows.deploymentDisabled")}
        </Alert>
      )}
      <Stack spacing={2}>
        <TextField
          label={t("xmlaWindows.delegatingAccounts")}
          value={accounts}
          onChange={(e) => {
            setAccounts(e.target.value);
            setDirty(true);
          }}
          helperText={t("xmlaWindows.delegatingAccountsHelp")}
          fullWidth
          size="small"
          disabled={!settingsQ.data || saveMut.isPending}
        />
        <FormControlLabel
          control={
            <Switch
              inputProps={{ "aria-describedby": "xmla-ntlm-help" }}
              checked={ntlm}
              disabled={!settingsQ.data || saveMut.isPending}
              onChange={(e) => {
                setNtlm(e.target.checked);
                setDirty(true);
              }}
            />
          }
          label={t("xmlaWindows.ntlmFallback")}
        />
        <Typography id="xmla-ntlm-help" variant="body2" color="text.secondary">
          {t("xmlaWindows.ntlmFallbackHelp")}
        </Typography>
        <FormControlLabel
          control={
            <Switch
              inputProps={{ "aria-describedby": "xmla-ntlm-password-help" }}
              checked={ntlmPassword}
              disabled={!settingsQ.data || saveMut.isPending}
              onChange={(e) => {
                setNtlmPassword(e.target.checked);
                setDirty(true);
              }}
            />
          }
          label={t("xmlaWindows.ntlmPassword")}
        />
        <Typography id="xmla-ntlm-password-help" variant="body2" color="text.secondary">
          {t("xmlaWindows.ntlmPasswordHelp")}
        </Typography>
        <Button
          variant="contained"
          size="small"
          onClick={() => saveMut.mutate()}
          disabled={!settingsQ.data || !dirty || saveMut.isPending}
          sx={{ alignSelf: "flex-start" }}
        >
          {saveMut.isPending ? <CircularProgress size={16} /> : t("xmlaWindows.save")}
        </Button>
        {saveMut.isSuccess && <Alert severity="success">{t("xmlaWindows.saved")}</Alert>}
        {saveMut.isError && <Alert severity="error">{extractApiError(saveMut.error, t("xmlaWindows.saveFailed"))}</Alert>}
      </Stack>
    </Box>
  );
}
