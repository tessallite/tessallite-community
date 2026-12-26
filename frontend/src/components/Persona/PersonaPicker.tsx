import { useId } from "react";
import { Alert, FormControl, InputLabel, MenuItem, Select, Stack, Typography } from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { useFactGroups, usePersonas } from "../../api/hooks";
import { useT } from "../../i18n";

interface Props {
  projectId: string;
  modelId: string;
  value: string | null;
  onChange: (personaId: string | null) => void;
  factGroupValue?: string | null;
  onFactGroupChange?: (factGroupId: string | null) => void;
  principalKey?: string | null;
  disabled?: boolean;
  size?: "small" | "medium";
  label?: string;
  factGroupLabel?: string;
  /** Author inspection can list all personas; the query owner still binds access. */
  forAudience?: boolean;
  /** Show a selector only where there is a choice to make: several personas,
   * several fact groups. With nothing to choose, one quiet line says so. */
  choicesOnly?: boolean;
  /** Accessible names when the visible labels are short because the model is
   * named beside the selectors. */
  accessibleName?: string;
  factGroupAccessibleName?: string;
}

const NONE = "__none__";

export default function PersonaPicker({
  projectId, modelId, value, onChange, factGroupValue = null, onFactGroupChange,
  principalKey, disabled = false, size = "small", label, factGroupLabel,
  forAudience = true, choicesOnly = false, accessibleName, factGroupAccessibleName,
}: Props) {
  const t = useT();
  const labelId = useId();
  const inputId = useId();
  const groupLabelId = useId();
  const groupInputId = useId();
  const nameId = useId();
  const groupNameId = useId();
  const personas = usePersonas(projectId, modelId, { forAudience, principalKey });
  const groups = useFactGroups(projectId, onFactGroupChange ? modelId : "", principalKey);
  const list = personas.data ?? [];
  const groupList = groups.data ?? [];
  const missingPersona = !!value && !list.some((p) => p.id === value);
  const missingGroup = !!factGroupValue && !groupList.some((g) => g.id === factGroupValue);
  // With no model there is nothing to load: the selector waits for a model, not for choices.
  const personaPending = !!modelId && (personas.isLoading || personas.isError || !personas.data);
  const groupPending = !!modelId && !!onFactGroupChange && (groups.isLoading || groups.isError || !groups.data);
  // One persona that also applies by default (the server's flag) leaves nothing
  // to choose: Automatic resolves to it. Show it as a fixed value.
  const fixedPersona = !choicesOnly && !personaPending && list.length === 1
    && list[0].applies_by_default === true && (!value || value === list[0].id) ? list[0] : null;
  const showPersona = choicesOnly ? list.length > 1 || missingPersona
    : !fixedPersona && (list.length > 0 || !!value || personaPending);
  const showGroup = !!onFactGroupChange && (groupList.length > 1 || missingGroup);
  const failed = personas.isError || (!!onFactGroupChange && groups.isError);
  const resolvedLabel = label ?? t("persona.defaultLabel");
  const groupLabel = factGroupLabel ?? t("persona.factGroupLabel");
  const unavailable = (id: string) => t("persona.unavailableChoice", { id });

  return (
    <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
      {accessibleName && <span id={nameId} style={visuallyHidden}>{accessibleName}</span>}
      {factGroupAccessibleName && <span id={groupNameId} style={visuallyHidden}>{factGroupAccessibleName}</span>}
      {showPersona && <FormControl size={size} sx={{ minWidth: 180 }}>
        <InputLabel id={labelId} htmlFor={inputId}>{resolvedLabel}</InputLabel>
        <Select id={inputId} labelId={labelId} label={resolvedLabel}
          inputProps={{ id: inputId, "aria-labelledby": accessibleName ? nameId : labelId }}
          SelectDisplayProps={accessibleName ? { "aria-labelledby": nameId } : undefined}
          value={value ?? NONE} disabled={disabled || personaPending}
          onChange={(event) => onChange(event.target.value === NONE ? null : event.target.value)}
          renderValue={(v) => v === NONE
            ? (personaPending ? t("persona.choicesLoading") : t("persona.automatic"))
            : list.find((p) => p.id === v)?.name ?? unavailable(v)}>
          <MenuItem value={NONE}><em>{t("persona.automatic")}</em></MenuItem>
          {missingPersona && <MenuItem value={value!} disabled>{unavailable(value!)}</MenuItem>}
          {list.map((p) => <MenuItem key={p.id} value={p.id}>{p.name}</MenuItem>)}
        </Select>
      </FormControl>}
      {fixedPersona && <Typography variant="body2">{resolvedLabel}: {fixedPersona.name}</Typography>}
      {showGroup && <FormControl size={size} sx={{ minWidth: 180 }}>
        <InputLabel id={groupLabelId} htmlFor={groupInputId}>{groupLabel}</InputLabel>
        <Select id={groupInputId} labelId={groupLabelId} label={groupLabel}
          inputProps={{ id: groupInputId, "aria-labelledby": factGroupAccessibleName ? groupNameId : groupLabelId }}
          SelectDisplayProps={factGroupAccessibleName ? { "aria-labelledby": groupNameId } : undefined}
          value={factGroupValue ?? NONE} disabled={disabled || groupPending}
          onChange={(event) => onFactGroupChange!(event.target.value === NONE ? null : event.target.value)}
          renderValue={(v) => v === NONE ? t("persona.automaticGroup")
            : groupList.find((g) => g.id === v)?.name ?? unavailable(v)}>
          <MenuItem value={NONE}><em>{t("persona.automaticGroup")}</em></MenuItem>
          {missingGroup && <MenuItem value={factGroupValue!} disabled>{unavailable(factGroupValue!)}</MenuItem>}
          {groupList.map((g) => <MenuItem key={g.id} value={g.id}>{g.name}</MenuItem>)}
        </Select>
      </FormControl>}
      {onFactGroupChange && !showGroup && groupList.length === 1 && !choicesOnly &&
        <Typography variant="caption" color="text.secondary">{groupLabel}: {groupList[0].name}</Typography>}
      {(groupPending || (choicesOnly && personaPending)) && !failed &&
        <Typography role="status" variant="caption" color="text.secondary">{t("persona.choicesLoading")}</Typography>}
      {choicesOnly && !showPersona && !showGroup && !personaPending && !groupPending && !failed &&
        <Typography variant="body2" color="text.secondary">{t("persona.noChoices")}</Typography>}
      {failed && <Alert severity="error">{t("persona.choicesUnavailable")}</Alert>}
      {!failed && (missingPersona || missingGroup) && !personaPending && !groupPending &&
        <Alert severity="warning">{t("persona.invalidChoice")}</Alert>}
    </Stack>
  );
}
