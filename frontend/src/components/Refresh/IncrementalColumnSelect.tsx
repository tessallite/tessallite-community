import { FormControl, FormHelperText, InputLabel, MenuItem, Select, TextField } from "@mui/material";
import type { IncrementalOptions } from "../../api/types";
import { useT } from "../../i18n";

type IncrementalColumnChoice = IncrementalOptions["columns"][number];

interface Props {
  /** The eligible columns, or null where the user may only read the saved policy. */
  columns: IncrementalColumnChoice[] | null;
  columnId: string | null;
  /** The saved column name, shown when there is no eligibility list to choose from. */
  savedName: string;
  onChange: (choice: IncrementalColumnChoice) => void;
  disabled?: boolean;
}

export default function IncrementalColumnSelect({ columns, columnId, savedName, onChange, disabled }: Props) {
  const t = useT();
  const label = t("rebuildMethod.dateColumnLabel");
  if (columns === null) {
    return (
      <TextField
        size="small"
        fullWidth
        label={label}
        value={savedName}
        disabled
        InputProps={{ readOnly: true }}
      />
    );
  }
  const selected = columns.find((column) => column.id === columnId);

  return (
    <FormControl size="small" fullWidth disabled={disabled} error={!selected}>
      <InputLabel>{label}</InputLabel>
      <Select
        inputProps={{ "aria-label": label }}
        value={selected?.id ?? ""}
        label={label}
        onChange={(e) => {
          const column = columns.find((option) => option.id === e.target.value);
          if (column) onChange(column);
        }}
      >
        {columns.map((column) => (
          <MenuItem key={column.id} value={column.id}>{column.label}</MenuItem>
        ))}
      </Select>
      {!selected && <FormHelperText>{t("rebuildMethod.chooseEligibleColumn")}</FormHelperText>}
    </FormControl>
  );
}
