/**
 * "Default date dimension" picker of the measure drawer (Bug-10929).
 *
 * The pick list is owned by the model service: it returns the model's date
 * dimensions that qualify for this measure, and the ones that do not with the
 * reason. Nothing is classified here.
 */
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  FormControl,
  FormHelperText,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Typography,
} from "@mui/material";
import { measuresApi } from "../../api/client";
import type { DefaultDateDimensionOption } from "../../api/types";
import { useT } from "../../i18n";

export interface DefaultDateValue {
  columnId: string;
  udaId: string;
}

interface Props {
  projectId: string;
  modelId: string;
  /** Table of the measure's source column; empty when it has none. */
  sourceTableId: string;
  /** Set when the measure is built on a user-defined attribute. */
  sourceUdaId: string;
  value: DefaultDateValue;
  onChange: (value: DefaultDateValue) => void;
  /** True when the chosen semi-additive behaviour needs a default date. */
  required: boolean;
}

const optionKey = (o: DefaultDateDimensionOption) =>
  o.column_id ? `column:${o.column_id}` : `uda:${o.uda_id}`;

export function defaultDateKey(value: DefaultDateValue): string {
  if (value.columnId) return `column:${value.columnId}`;
  if (value.udaId) return `uda:${value.udaId}`;
  return "";
}

export function parseDefaultDateKey(key: string): DefaultDateValue {
  if (key.startsWith("column:")) return { columnId: key.slice(7), udaId: "" };
  if (key.startsWith("uda:")) return { columnId: "", udaId: key.slice(4) };
  return { columnId: "", udaId: "" };
}

export default function DefaultDateDimensionField({
  projectId,
  modelId,
  sourceTableId,
  sourceUdaId,
  value,
  onChange,
  required,
}: Props) {
  const t = useT();
  const options = useQuery({
    queryKey: [
      "default-date-dimensions", projectId, modelId, sourceTableId, sourceUdaId,
    ],
    queryFn: () =>
      measuresApi.listDefaultDateDimensions(
        projectId,
        modelId,
        sourceUdaId
          ? { user_defined_attribute_id: sourceUdaId }
          : sourceTableId
            ? { source_table_id: sourceTableId }
            : {},
      ),
    staleTime: 30_000,
  });

  const eligible = options.data?.eligible ?? [];
  const ineligible = options.data?.ineligible ?? [];
  const current = defaultDateKey(value);
  const currentEligible = eligible.some((o) => optionKey(o) === current);
  // A stored date that no longer qualifies stays visible so the modeller can
  // see it and replace it; the server refuses it on save.
  const stale = current && options.data && !currentEligible
    ? ineligible.find((o) => o.kind && optionKey(o) === current)
    : undefined;
  const notJoined = ineligible.filter((o) => o.reason === "not_joined");
  const otherFacts = ineligible.filter((o) => o.reason === "other_fact_table");
  const missing = required && !current;
  const label = (o: DefaultDateDimensionOption) =>
    o.table_name ? `${o.display_name} (${o.table_name})` : o.display_name;

  return (
    <FormControl fullWidth margin="dense" error={missing || !!stale}>
      <InputLabel>{t("measures.defaultDateLabel")}</InputLabel>
      <Select
        value={current}
        label={t("measures.defaultDateLabel")}
        onChange={(e) => onChange(parseDefaultDateKey(e.target.value))}
        inputProps={{"aria-label": t("measures.defaultDateLabel"),  "data-testid": "default-date-dimension" }}
      >
        <MenuItem value="">{t("common.none")}</MenuItem>
        {current && !currentEligible && (
          <MenuItem value={current}>
            {stale ? label(stale) : t("measures.defaultDateUnknown")}
          </MenuItem>
        )}
        {eligible.map((o) => (
          <MenuItem key={optionKey(o)} value={optionKey(o)}>
            {label(o)}
          </MenuItem>
        ))}
      </Select>
      <FormHelperText>
        {missing ? t("measures.defaultDateRequired") : t("measures.defaultDateHelp")}
      </FormHelperText>
      {current && options.data && !currentEligible && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          {t("measures.defaultDateStale")}
        </Alert>
      )}
      {options.data && eligible.length === 0 && (
        <Alert severity="info" sx={{ mt: 1 }}>
          {t("measures.defaultDateNoneEligible")}
        </Alert>
      )}
      <Typography variant="caption" color="text.secondary" sx={{ mt: 0.5 }}>
        {t("measures.defaultDateNotListedHelp")}
        {notJoined.length > 0 &&
          ` ${t("measures.defaultDateNotJoined", {
            names: notJoined.map((o) => o.display_name).join(", "),
          })}`}
        {otherFacts.length > 0 &&
          ` ${t("measures.defaultDateOtherFact", {
            names: otherFacts.map((o) => o.display_name).join(", "),
          })}`}
      </Typography>
    </FormControl>
  );
}
interface InheritedProps {
  projectId: string;
  modelId: string;
  /** Name of the base measure the variant is built on. */
  baseName: string;
  /** Table of the base measure's source column; empty when it has none. */
  baseSourceTableId: string;
  /** Set when the base measure is built on a user-defined attribute. */
  baseSourceUdaId: string;
  /** The base measure's default date dimension. */
  value: DefaultDateValue;
}

/**
 * Default date dimension of a time variant (Bug-10950, Bug-10951).
 *
 * A variant has no date setting of its own: it works from its base measure's
 * default date dimension. The field is shown read-only, with the base
 * measure's name, and says what to do when the base has none.
 */
export function InheritedDefaultDateField({
  projectId,
  modelId,
  baseName,
  baseSourceTableId,
  baseSourceUdaId,
  value,
}: InheritedProps) {
  const t = useT();
  const current = defaultDateKey(value);
  const options = useQuery({
    queryKey: [
      "default-date-dimensions", projectId, modelId, baseSourceTableId, baseSourceUdaId,
    ],
    queryFn: () =>
      measuresApi.listDefaultDateDimensions(
        projectId,
        modelId,
        baseSourceUdaId
          ? { user_defined_attribute_id: baseSourceUdaId }
          : baseSourceTableId
            ? { source_table_id: baseSourceTableId }
            : {},
      ),
    staleTime: 30_000,
    enabled: !!current,
  });
  const match = [
    ...(options.data?.eligible ?? []),
    ...(options.data?.ineligible ?? []),
  ].find((o) => o.kind && optionKey(o) === current);
  const shown = !current
    ? t("measures.inheritedDateNotSet")
    : match
      ? match.table_name
        ? `${match.display_name} (${match.table_name})`
        : match.display_name
      : options.isLoading
        ? ""
        : t("measures.defaultDateUnknown");
  return (
    <TextField
      fullWidth
      margin="dense"
      label={t("measures.defaultDateLabel")}
      value={shown}
      error={!current}
      helperText={
        current
          ? t("measures.inheritedDateHelp", { name: baseName })
          : t("measures.inheritedDateMissing", { name: baseName })
      }
      InputProps={{ readOnly: true }}
      inputProps={{ "data-testid": "inherited-default-date-dimension" }}
    />
  );
}
