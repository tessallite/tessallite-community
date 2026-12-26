import { useMemo, useState } from "react";
import { extractApiError } from "../../utils/extractApiError";
import { useSessionGuard } from "../../api/auth";
import { useFreshSettingsQuery } from "./useFreshSettingsQuery";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  TextField,
  Typography,
} from "@mui/material";
import SaveIcon from "@mui/icons-material/Save";
import { brandingApi, type BrandingConfig } from "../../api/client";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { isBrandingColour } from "../../utils/brandingColour";
import { BRANDING_CHANGED_EVENT } from "../../utils/brandingEvents";
import { useT } from "../../i18n";

export default function BrandingPanel() {
  const t = useT();
  const tenantId = safeLocalGet("tenant_id", "");
  const qc = useQueryClient();
  const current = useSessionGuard();
  const queryKey = useMemo(() => ["branding-editor", tenantId], [tenantId]);
  const { query: brandingQuery, ready, isWriteBlocked } = useFreshSettingsQuery(
    queryKey, (signal) => brandingApi.get(tenantId, signal),
  );
  const [changes, setChanges] = useState<Partial<BrandingConfig>>({});
  const form = { ...brandingQuery.data, ...changes };

  const primaryInvalid = Boolean(changes.primary_color && !isBrandingColour(changes.primary_color));
  const secondaryInvalid = Boolean(changes.secondary_color && !isBrandingColour(changes.secondary_color));
  const saveMut = useMutation({
    mutationKey: queryKey,
    mutationFn: () => brandingApi.update(tenantId, changes),
    onSuccess: (saved) => {
      if (!current()) return;
      qc.setQueryData(queryKey, saved);
      setChanges({});
      qc.invalidateQueries({ queryKey: ["branding", tenantId] });
      window.dispatchEvent(new Event(BRANDING_CHANGED_EVENT));
    },
  });

  if (!tenantId || brandingQuery.isError) {
    return <Alert severity="error">{extractApiError(brandingQuery.error, t("branding.loadFailed"))}</Alert>;
  }
  if (!ready || !brandingQuery.data) {
    return (
      <Box sx={{ p: 3, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  return (
    <Box sx={{ p: 2, maxWidth: 520 }}>
      <Typography variant="h6" sx={{ mb: 2 }}>
        {t("branding.title")}
      </Typography>

      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        {t("branding.description")}
      </Typography>

      <Box component="fieldset" disabled={saveMut.isPending} sx={{ border: 0, p: 0, display: "flex", flexDirection: "column", gap: 2 }}>
        <TextField
          label={t("branding.appTitle")}
          size="small"
          value={form.app_title ?? ""}
          onChange={(e) =>
            setChanges({ ...changes, app_title: e.target.value || null })
          }
          helperText={t("branding.appTitleHelp")}
        />
        <TextField
          label={t("branding.logoUrl")}
          size="small"
          value={form.logo_url ?? ""}
          onChange={(e) =>
            setChanges({ ...changes, logo_url: e.target.value || null })
          }
          helperText={t("branding.logoUrlHelp")}
        />
        <Box sx={{ display: "flex", gap: 2 }}>
          <TextField
            label={t("branding.primaryColour")}
            size="small"
            error={primaryInvalid}
            value={form.primary_color ?? ""}
            onChange={(e) =>
              setChanges({ ...changes, primary_color: e.target.value || null })
            }
            helperText={t("branding.primaryColourHelp")}
            sx={{ flex: 1 }}
            InputProps={{
              endAdornment: isBrandingColour(form.primary_color) ? (
                <Box
                  sx={{
                    width: 20,
                    height: 20,
                    borderRadius: 0.5,
                    bgcolor: form.primary_color,
                    border: 1,
                    borderColor: "divider",
                    ml: 1,
                  }}
                />
              ) : undefined,
            }}
          />
          <TextField
            label={t("branding.secondaryColour")}
            size="small"
            error={secondaryInvalid}
            value={form.secondary_color ?? ""}
            onChange={(e) =>
              setChanges({ ...changes, secondary_color: e.target.value || null })
            }
            helperText={t("branding.secondaryColourHelp")}
            sx={{ flex: 1 }}
            InputProps={{
              endAdornment: isBrandingColour(form.secondary_color) ? (
                <Box
                  sx={{
                    width: 20,
                    height: 20,
                    borderRadius: 0.5,
                    bgcolor: form.secondary_color,
                    border: 1,
                    borderColor: "divider",
                    ml: 1,
                  }}
                />
              ) : undefined,
            }}
          />
        </Box>
        <TextField
          label={t("branding.fontFamily")}
          size="small"
          value={form.font_family ?? ""}
          onChange={(e) =>
            setChanges({ ...changes, font_family: e.target.value || null })
          }
          helperText={t("branding.fontFamilyHelp")}
        />
      </Box>

      {saveMut.isError && (
        <Alert severity="error" sx={{ mt: 2 }}>
          {extractApiError(saveMut.error, t("branding.saveFailed"))}
        </Alert>
      )}
      {saveMut.isSuccess && (
        <Alert severity="success" sx={{ mt: 2 }}>
          {t("branding.saved")}
        </Alert>
      )}

      <Box sx={{ mt: 3 }}>
        <Button
          variant="contained"
          startIcon={
            saveMut.isPending ? <CircularProgress size={14} /> : <SaveIcon />
          }
          onClick={() => { if (!isWriteBlocked()) saveMut.mutate(); }}
          disabled={primaryInvalid || secondaryInvalid || isWriteBlocked() || !Object.keys(changes).length}
        >
          {t("branding.save")}
        </Button>
      </Box>
    </Box>
  );
}
