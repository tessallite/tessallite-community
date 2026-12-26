import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, Autocomplete, Box, Button, Stack, TextField, Typography } from "@mui/material";
import { modelsApi } from "../../api/client";
import { useDimensions, useModel } from "../../api/hooks";
import type { Dimension } from "../../api/types";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";
import { ui } from "../../theme/tokens";

type Props = {
  projectId: string;
  modelId: string;
};

/**
 * The model's default drill-through columns: the dimensions shown in the
 * detail rows of every measure that has no column set of its own. A model
 * setting, kept beside the per-measure set so the modeller sees both rules in
 * one place. The order chosen here is the column order of the detail rows.
 */
export function DefaultDrillColumnsField({ projectId, modelId }: Props) {
  const t = useT();
  const queryClient = useQueryClient();
  const model = useModel(projectId, modelId);
  const dimensions = useDimensions(projectId, modelId);
  const saved = model.data?.default_drill_dimension_ids ?? null;
  const [chosen, setChosen] = useState<string[]>([]);

  useEffect(() => {
    setChosen(saved ?? []);
  }, [saved]);

  const save = useMutation({
    mutationFn: () =>
      modelsApi.update(projectId, modelId, { default_drill_dimension_ids: chosen }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["models", projectId, modelId] });
    },
  });

  const options = dimensions.data ?? [];
  const byId = new Map(options.map((d) => [d.id, d]));
  const value = chosen
    .map((id) => byId.get(id))
    .filter((d): d is Dimension => d !== undefined);
  const unchanged = JSON.stringify(chosen) === JSON.stringify(saved ?? []);

  return (
    <Box sx={{ mt: 1, pt: 1.5, borderTop: 1, borderColor: "divider" }}>
      <Typography variant="subtitle2">{t("drillThrough.modelDefaultTitle")}</Typography>
      <Typography variant="caption" sx={{ color: ui.muted, display: "block", mb: 1 }}>
        {t("drillThrough.modelDefaultHelp")}
      </Typography>
      {save.isError && (
        <Alert severity="error" sx={{ mb: 1 }}>
          {extractApiError(save.error, t("drillThrough.saveFailed"))}
        </Alert>
      )}
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <Autocomplete
          multiple
          size="small"
          sx={{ flex: 1 }}
          options={options}
          getOptionLabel={(o) => o.display_name || o.name}
          isOptionEqualToValue={(a, b) => a.id === b.id}
          value={value}
          onChange={(_, next) => setChosen(next.map((d) => d.id))}
          loading={dimensions.isLoading || model.isLoading}
          renderInput={(params) => (
            <TextField
              {...params}
              label={t("drillThrough.modelDefaultLabel")}
              placeholder={t("drillThrough.addDimensions")}
            />
          )}
        />
        <Button
          variant="outlined"
          onClick={() => save.mutate()}
          disabled={save.isPending || unchanged}
        >
          {save.isPending ? t("common.saving") : t("drillThrough.modelDefaultSave")}
        </Button>
      </Stack>
    </Box>
  );
}

export default DefaultDrillColumnsField;
