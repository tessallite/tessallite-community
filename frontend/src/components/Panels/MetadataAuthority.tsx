// Revival plan Lane 9: which system owns each metadata property of a project.
// The values are the project settings metadata.authority.{description,owner,formula,format};
// a property owned by a catalog is not pushed to that catalog (model-service).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, FormControl, InputLabel, MenuItem, Select, Stack, Typography } from "@mui/material";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { modelsApi, projectSettingsApi } from "../../api/client";

export const METADATA_PROPERTIES = ["description", "owner", "formula", "format"] as const;
export type MetadataProperty = (typeof METADATA_PROPERTIES)[number];
const OWNERS = ["tessallite", "collibra", "solidatus"] as const;

const KEY = (property: MetadataProperty) => `metadata.authority.${property}`;
const CATALOG_LABEL: Record<string, string> = { collibra: "Collibra", solidatus: "Solidatus" };

export function useMetadataAuthority(projectId: string | undefined) {
  const query = useQuery({
    queryKey: ["project-settings", projectId, "metadata-authority"],
    queryFn: () => projectSettingsApi.list(projectId!),
    enabled: !!projectId,
  });
  const owners = {} as Record<MetadataProperty, string>;
  for (const property of METADATA_PROPERTIES) {
    const item = query.data?.find((i) => i.key === KEY(property));
    owners[property] = typeof item?.effective_value === "string" ? item.effective_value : "tessallite";
  }
  return { owners, isLoading: query.isLoading, isError: query.isError };
}

/** "Managed in Collibra": shown under a field whose property a catalog owns. */
export function ManagedInCatalogNote({
  projectId,
  property,
}: {
  projectId: string | undefined;
  property: MetadataProperty;
}) {
  const t = useT();
  const { owners } = useMetadataAuthority(projectId);
  const catalog = CATALOG_LABEL[owners[property]];
  if (!catalog) return null;
  return (
    <Typography variant="caption" color="text.secondary" display="block" data-testid={`managed-in-${property}`}>
      {t("metadataAuthority.managedIn", { catalog })}
    </Typography>
  );
}

/** Model Builder → Settings → Metadata authority (applies to the whole project). */
export function MetadataAuthorityPanel({ projectId, modelId }: { projectId: string; modelId?: string }) {
  const t = useT();
  const qc = useQueryClient();
  const { owners, isLoading, isError } = useMetadataAuthority(projectId);
  const model = useQuery({
    queryKey: ["catalog-import-provenance", projectId, modelId],
    queryFn: () => modelsApi.get(projectId, modelId!),
    enabled: !!modelId,
  });
  const save = useMutation({
    mutationFn: ({ property, owner }: { property: MetadataProperty; owner: string }) =>
      projectSettingsApi.put(projectId, KEY(property), owner),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["project-settings", projectId] }),
  });
  if (isLoading) return null;
  return (
    <Box sx={{ maxWidth: 520, py: 1 }}>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        {t("metadataAuthority.intro")}
      </Typography>
      {isError && <Alert severity="error">{t("metadataAuthority.loadFailed")}</Alert>}
      <Stack spacing={2}>
        {METADATA_PROPERTIES.map((property) => (
          <FormControl key={property} size="small" fullWidth>
            <InputLabel id={`authority-${property}`}>{t(`metadataAuthority.property.${property}`)}</InputLabel>
            <Select
              labelId={`authority-${property}`}
              label={t(`metadataAuthority.property.${property}`)}
              value={owners[property]}
              onChange={(e) => save.mutate({ property, owner: String(e.target.value) })}
              disabled={save.isPending}
            >
              {OWNERS.map((owner) => (
                <MenuItem key={owner} value={owner}>
                  {t(`metadataAuthority.system.${owner}`)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
        ))}
      </Stack>
      {save.isError && <Alert severity="error" sx={{ mt: 2 }}>{t("metadataAuthority.saveFailed")}</Alert>}
      <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 2 }}>
        {t("metadataAuthority.readBackNote")}
      </Typography>
      {modelId && (
        <Box sx={{ mt: 2 }}>
          <Typography variant="subtitle2">{t("metadataAuthority.importProvenanceTitle")}</Typography>
          {model.isError && <Alert severity="error">{t("metadataAuthority.importProvenanceFailed")}</Alert>}
          {!model.isLoading && !model.isError && (model.data?.catalog_import_provenance?.length ? (
            <Stack spacing={0.5}>
              {model.data.catalog_import_provenance.map((entry) => (
                <Typography key={`${entry.object_type}:${entry.object_id}:${entry.property}`} variant="body2">
                  {t(`metadataAuthority.object.${entry.object_type}`)} {entry.object_name} · {t(`metadataAuthority.property.${entry.property}`)} · {t(`metadataAuthority.importSource.${entry.source}`)} · {formatDateTime(entry.imported_at)}
                </Typography>
              ))}
            </Stack>
          ) : <Typography variant="body2">{t("metadataAuthority.noImportProvenance")}</Typography>)}
        </Box>
      )}
    </Box>
  );
}
