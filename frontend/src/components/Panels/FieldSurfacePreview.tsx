import { Alert, Box, Chip, CircularProgress, Stack, Typography } from "@mui/material";
import { useBuilderWorkingScope, useFieldSurface, useModel } from "../../api/hooks";
import { useT } from "../../i18n";

/**
 * What the working persona and fact group (chosen in the builder header) can
 * use on the deployed model, as bound by the model service. Read-only: the
 * list comes from the governed field-surface endpoint, never from draft rows.
 */
export default function FieldSurfacePreview({ projectId, modelId }: { projectId: string; modelId: string }) {
  const t = useT();
  const model = useModel(projectId, modelId);
  const working = useBuilderWorkingScope(projectId, modelId);
  const surface = useFieldSurface(projectId, modelId, {
    ...working.scope,
    deployedVersionId: working.scope.deployedVersionId ?? null,
    principalKey: working.scope.principalKey ?? null,
  }, working.ready);

  if (model.data && !model.data.deployed_version_id) {
    return <Alert severity="info">{t("fieldSurface.notDeployed")}</Alert>;
  }
  if (surface.isLoading || !working.ready) return <CircularProgress size={18} />;
  if (surface.isError || !surface.data) return <Alert severity="error">{t("fieldSurface.loadError")}</Alert>;

  const data = surface.data;
  const unavailable = data.targets.filter((target) => target.status === "unavailable");
  const section = (title: string, names: string[]) => (
    <Box mb={1.5}>
      <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
        {title} ({names.length})
      </Typography>
      {names.length === 0 ? (
        <Typography variant="caption" color="text.secondary">{t("fieldSurface.none")}</Typography>
      ) : (
        <Stack direction="row" flexWrap="wrap" gap={0.5}>
          {names.map((name) => <Chip key={name} label={name} size="small" variant="outlined" />)}
        </Stack>
      )}
    </Box>
  );

  return (
    <Box data-testid="field-surface-preview">
      <Typography variant="body2" color="text.secondary" mb={1.5}>
        {t("fieldSurface.intro")}
      </Typography>
      {section(t("fieldSurface.measures"), data.measure_names)}
      {section(t("fieldSurface.dimensions"), data.dimension_names)}
      {section(t("fieldSurface.hierarchies"), data.hierarchy_names ?? [])}
      {unavailable.length > 0 && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          {t("fieldSurface.unavailableTargets", { count: unavailable.length })}
        </Alert>
      )}
    </Box>
  );
}
