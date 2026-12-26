import {
  Box,
  Button,
  Checkbox,
  Chip,
  FormControl,
  FormControlLabel,
  FormHelperText,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Typography,
} from "@mui/material";
import { invalidByteCap, isFieldVisible, type ConnField } from "./connectionFields";

/**
 * Renders a list of ConnField definitions as MUI form controls.
 * Shared by Connections page and SourcesPanel / TargetPanel.
 */
export function renderConnFields(
  fields: ConnField[],
  values: Record<string, string>,
  onChange: (key: string, val: string) => void,
  t: (key: string) => string = (k) => k,
  editCredentials = false,
) {
  return fields
    .filter((f) => isFieldVisible(f, values))
    .map((f) => {
      if (f.type === "select") {
        return (
          <FormControl key={f.key} fullWidth margin="normal">
            <InputLabel>{t(f.label)}</InputLabel>
            <Select inputProps={{ "aria-label": t(f.label) }}
              value={values[f.key] ?? f.defaultValue ?? ""}
              label={t(f.label)}
              onChange={(e) => onChange(f.key, e.target.value)}
            >
              {f.options?.map((o) => (
                <MenuItem key={o.value} value={o.value}>
                  {t(o.label)}
                </MenuItem>
              ))}
            </Select>
            {f.helperText && <FormHelperText>{t(f.helperText)}</FormHelperText>}
          </FormControl>
        );
      }

      if (f.type === "checkbox") {
        const checked = (values[f.key] ?? f.defaultValue ?? "") === "true";
        return (
          <Box key={f.key} sx={{ mt: 1 }}>
            <FormControlLabel
              control={
                <Checkbox
                  checked={checked}
                  onChange={(e) => onChange(f.key, e.target.checked ? "true" : "false")}
                />
              }
              label={t(f.label)}
            />
            {f.helperText && (
              <Typography variant="caption" color="text.secondary" display="block" sx={{ ml: 4 }}>
                {t(f.helperText)}
              </Typography>
            )}
          </Box>
        );
      }

      const value = values[f.key] ?? "";
      const capError = invalidByteCap(f, value);
      const explicitValue = value === "__EMPTY__" || value === "__CLEAR__";
      const credentialEdit = editCredentials && f.group === "credentials" && f.type !== "number";
      const pem = f.fileFormat === "pem";
      const field =
        f.type === "file" ? (
          <Box key={f.key} sx={{ mt: 2, mb: 1 }}>
            <Typography variant="body2" fontWeight={600} mb={0.5}>
              {t(f.label)} {f.required && t("connFields.requiredIndicator")}
            </Typography>
            {f.helperText && (
              <Typography
                variant="caption"
                color="text.secondary"
                display="block"
                mb={1}
              >
                {t(f.helperText)}
              </Typography>
            )}
            <Button
              variant="outlined"
              component="label"
              size="small"
              sx={{ mr: 1 }}
              disabled={credentialEdit && explicitValue}
            >
              {t(pem ? "connFields.uploadPem" : "connFields.uploadJson")}
              <input
                type="file"
                accept={pem ? ".pem,.crt,.cer" : ".json"}
                hidden
                disabled={credentialEdit && explicitValue}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (!file) return;
                  const reader = new FileReader();
                  reader.onload = () =>
                    onChange(f.key, reader.result as string);
                  reader.readAsText(file);
                }}
              />
            </Button>
            {value && !(credentialEdit && explicitValue) && (
              <Chip
                label={t("connFields.fileLoaded")}
                size="small"
                color="success"
                sx={{ ml: 1 }}
              />
            )}
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={1}
            >
              {t(pem ? "connFields.pastePem" : "connFields.pasteJson")}
            </Typography>
            <TextField
              fullWidth
              margin="dense"
              multiline
              rows={3}
              value={credentialEdit && explicitValue ? "" : value}
              disabled={credentialEdit && explicitValue}
              onChange={(e) => onChange(f.key, e.target.value)}
              placeholder={pem ? undefined : t("connFields.jsonPlaceholder")}
              inputProps={pem ? { "aria-label": t(f.label) } : undefined}
              size="small"
            />
          </Box>
        ) : (
          <TextField
            key={f.key}
            label={`${t(f.label)}${f.required ? ` ${t("connFields.requiredIndicator")}` : ""}`}
            fullWidth
            margin="normal"
            type={
              f.type === "password"
                ? "password"
                : f.type === "number"
                  ? "number"
                  : "text"
            }
            value={credentialEdit && explicitValue ? "" : value}
            disabled={credentialEdit && explicitValue}
            onChange={(e) => onChange(f.key, e.target.value)}
            placeholder={f.placeholder}
            inputProps={f.type === "byteCap" ? { inputMode: "numeric" } : undefined}
            error={capError}
            helperText={capError ? t("conn.bigquery.invalidByteCap") : f.helperText ? t(f.helperText) : undefined}
          />
        );
      if (!credentialEdit) return field;
      const actionLabel = `${t("connFields.valueAction")} — ${t(f.label)}`;
      return (
        <Box key={f.key}>
          {field}
          <FormControl fullWidth size="small">
            <InputLabel id={`credential-action-${f.key}`}>{actionLabel}</InputLabel>
            <Select
              labelId={`credential-action-${f.key}`}
              label={actionLabel}
              value={explicitValue ? value : value ? "entered" : "keep"}
              onChange={(e) => onChange(f.key, e.target.value === "entered" || e.target.value === "keep" ? "" : e.target.value)}
            >
              <MenuItem value={value && !explicitValue ? "entered" : "keep"}>
                {t(value && !explicitValue ? "connFields.useEnteredValue" : "connFields.keepStoredValue")}
              </MenuItem>
              {explicitValue && <MenuItem value="entered">{t("connFields.enterValue")}</MenuItem>}
              {/* Bug-11627: a required field cannot be stored empty or removed. */}
              {!f.required && <MenuItem value="__EMPTY__">{t("connFields.storeEmptyValue")}</MenuItem>}
              {!f.required && <MenuItem value="__CLEAR__">{t("connFields.removeStoredValue")}</MenuItem>}
            </Select>
          </FormControl>
        </Box>
      );
    });
}
