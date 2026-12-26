import { Autocomplete, Checkbox, Chip, TextField } from "@mui/material";
import { useT } from "../../i18n";
import type { AssignablePersona } from "../../api/types";

/** Multi-select of the tenant's personas, grouped by project and model. */
export default function UserPersonasPicker({
  personas,
  loading,
  value,
  onChange,
}: {
  personas: AssignablePersona[];
  loading: boolean;
  value: string[];
  onChange: (personaIds: string[]) => void;
}) {
  const t = useT();
  return (
    <Autocomplete
      multiple
      disableCloseOnSelect
      size="small"
      loading={loading}
      disabled={loading}
      options={personas}
      value={personas.filter((p) => value.includes(p.id))}
      onChange={(_, selected) => onChange(selected.map((p) => p.id))}
      groupBy={(p) => `${p.project_name} / ${p.model_name}`}
      getOptionLabel={(p) => `${p.name} (${p.model_name})`}
      getOptionKey={(p) => p.id}
      isOptionEqualToValue={(option, selected) => option.id === selected.id}
      renderOption={({ key, ...props }, p, { selected }) => (
        <li key={key} {...props}>
          <Checkbox size="small" checked={selected} sx={{ mr: 1, p: 0.5 }} />
          {p.name}
        </li>
      )}
      renderTags={(selected, getTagProps) =>
        selected.map((p, index) => (
          <Chip
            {...getTagProps({ index })}
            key={p.id}
            size="small"
            label={`${p.name} (${p.model_name})`}
          />
        ))
      }
      renderInput={(params) => (
        <TextField
          {...params}
          label={t("users.personasLabel")}
          helperText={t("users.personasHelp")}
        />
      )}
    />
  );
}
