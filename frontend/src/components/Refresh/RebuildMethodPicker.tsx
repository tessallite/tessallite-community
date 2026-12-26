import type { ReactNode } from "react";
import {
  Alert,
  Button,
  FormControl,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";

export type RebuildMethod = "full" | "incremental";

interface Props {
  method: RebuildMethod;
  onMethodChange: (m: RebuildMethod) => void;
  /** Bug-10651: the date-column chooser (an ``IncrementalColumnSelect``). */
  incrementalColumnField?: ReactNode;
  incrementalUnavailable?: string;
  /** The saved method is incremental and no append-only declaration is active. */
  incrementalSuspended?: boolean;
  /** Declares the source append-only when the modeller chooses to resume. */
  onResumeIncremental?: () => void;
  lookbackDays?: number;
  onLookbackChange?: (days: number) => void;
  fullRebuildIntervalDays?: number | null;
  onFullRebuildIntervalChange?: (days: number | null) => void;
  disabled?: boolean;
  size?: "small" | "medium";
}

export default function RebuildMethodPicker({
  method,
  onMethodChange,
  incrementalColumnField,
  incrementalUnavailable,
  incrementalSuspended = false,
  onResumeIncremental,
  lookbackDays = 1,
  onLookbackChange,
  fullRebuildIntervalDays = null,
  onFullRebuildIntervalChange,
  disabled,
  size = "small",
}: Props) {
  const t = useT();

  return (
    <Stack spacing={1.5} data-testid="rebuild-method-picker">
      <FormControl size={size} fullWidth disabled={disabled}>
        <InputLabel>{t("rebuildMethod.methodLabel")}</InputLabel>
        <Select inputProps={{ "aria-label": t("rebuildMethod.methodLabel") }}
          value={method}
          label={t("rebuildMethod.methodLabel")}
          onChange={(e) => onMethodChange(e.target.value as RebuildMethod)}
          data-testid="rebuild-method-select"
        >
          <MenuItem value="full">{t("rebuildMethod.fullRebuild")}</MenuItem>
          {!incrementalUnavailable && (
            <MenuItem value="incremental">{t("rebuildMethod.incrementalRebuild")}</MenuItem>
          )}
          {incrementalUnavailable && method === "incremental" && (
            <MenuItem value="incremental" disabled>{t("rebuildMethod.ineligibleSavedMethod")}</MenuItem>
          )}
        </Select>
      </FormControl>

      {incrementalUnavailable && <Alert severity="info">{incrementalUnavailable}</Alert>}
      {method === "incremental" && !incrementalUnavailable && (
        <>
          {incrementalSuspended ? (
            <Alert
              severity="warning"
              data-testid="incremental-suspended-notice"
              action={onResumeIncremental && !disabled && (
                <Button color="inherit" size="small" onClick={onResumeIncremental}>
                  {t("rebuildMethod.resumeIncremental")}
                </Button>
              )}
            >
              {t("rebuildMethod.incrementalSuspended")}
            </Alert>
          ) : (
            <Alert severity="info" data-testid="append-only-contract-notice">
              {t("rebuildMethod.appendOnlyNotice")}
            </Alert>
          )}
          {incrementalColumnField}
          <TextField
            label={t("rebuildMethod.lookbackLabel")}
            type="number"
            size={size}
            fullWidth
            value={lookbackDays}
            onChange={(e) => onLookbackChange?.(Number(e.target.value))}
            disabled={disabled}
            inputProps={{ min: 0, max: 90 }}
          />
          <Typography variant="caption" color="text.secondary">
            {t("rebuildMethod.lookbackHelp")}
          </Typography>
          <TextField
            label={t("rebuildMethod.fullRebuildIntervalLabel")}
            type="number"
            size={size}
            fullWidth
            value={fullRebuildIntervalDays ?? ""}
            onChange={(e) => {
              const raw = e.target.value;
              onFullRebuildIntervalChange?.(raw === "" ? null : Number(raw));
            }}
            disabled={disabled}
            inputProps={{ min: 1 }}
            helperText={t("rebuildMethod.fullRebuildIntervalHelp")}
          />
        </>
      )}
    </Stack>
  );
}
