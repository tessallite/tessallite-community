// Revival plan Lane 9: import parameters shared by the dbt, Cube and AtScale imports.
// Imports always create a new model; these only name it and bind it to a connection.
import { MenuItem, Stack, TextField } from "@mui/material";
import type { ImportParameters } from "../../api/importExportApi";
import { useConnections } from "../../api/hooks";
import { useT } from "../../i18n";

type Props = {
  projectId: string;
  value: ImportParameters;
  onChange: (value: ImportParameters) => void;
};

export default function ImportParametersFields({ projectId, value, onChange }: Props) {
  const t = useT();
  return (
    <Stack spacing={2}>
      <TextField
        size="small"
        label={t("importDialog.targetModelName")}
        helperText={t("importDialog.targetModelNameHelp")}
        value={value.model_name ?? ""}
        onChange={(e) => onChange({ ...value, model_name: e.target.value })}
      />
      <ImportConnectionField
        projectId={projectId}
        value={value.connection_id}
        onChange={(connection_id) => onChange({ ...value, connection_id })}
      />
    </Stack>
  );
}

export function ImportConnectionField({
  projectId,
  value,
  onChange,
  defaultOption,
  helperText,
}: {
  projectId: string;
  value?: string;
  onChange: (id: string | undefined) => void;
  defaultOption?: string;
  helperText?: string;
}) {
  const t = useT();
  const connections = useConnections(projectId);
  return (
    <TextField
      select
      size="small"
      label={t("importDialog.targetConnection")}
      value={value ?? ""}
      helperText={helperText}
      onChange={(e) => onChange(e.target.value || undefined)}
    >
      <MenuItem value="">{defaultOption ?? t("importDialog.targetConnectionPlaceholder")}</MenuItem>
      {(connections.data ?? []).map((c) => (
        <MenuItem key={c.id} value={c.id}>
          {c.display_name}
        </MenuItem>
      ))}
    </TextField>
  );
}
