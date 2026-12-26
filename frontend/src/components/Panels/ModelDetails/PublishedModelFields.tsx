import { Alert, CircularProgress, Stack, Table, TableBody, TableCell, TableHead, TableRow } from "@mui/material";
import { useParams } from "react-router-dom";
import { useBuilderWorkingScope, useDimensions, useHierarchies, useMeasures } from "../../../api/hooks";
import { useT } from "../../../i18n";
import PersonaPicker from "../../Persona/PersonaPicker";

export default function PublishedModelFields() {
  const t = useT();
  const { projectId = "", modelId = "" } = useParams<{ projectId: string; modelId: string }>();
  const working = useBuilderWorkingScope(projectId, modelId);
  const scopedModel = working.ready ? modelId : "";
  const dimensions = useDimensions(projectId, scopedModel, working.scope);
  const measures = useMeasures(projectId, scopedModel, working.scope);
  const hierarchies = useHierarchies(projectId, scopedModel, working.scope);
  const fields = [
    { kind: t("panels.dimensions"), rows: dimensions.data ?? [] },
    { kind: t("panels.measures"), rows: measures.data ?? [] },
    { kind: t("panels.hierarchies"), rows: hierarchies.data ?? [] },
  ];

  return (
    <Stack spacing={2} sx={{ p: 2 }}>
      <PersonaPicker
        projectId={projectId}
        modelId={modelId}
        value={working.personaId}
        onChange={working.setPersonaId}
        factGroupValue={working.factGroupId}
        onFactGroupChange={working.setFactGroupId}
        principalKey={working.scope.principalKey}
        disabled={!working.scope.principalKey}
        label={t("modelDetails.persona")}
        forAudience
      />
      {working.loading || dimensions.isLoading || measures.isLoading || hierarchies.isLoading ? (
        <CircularProgress size={24} />
      ) : working.model.isError || working.personas.isError || working.groups.isError ||
           dimensions.isError || measures.isError || hierarchies.isError ? (
        <Alert severity="error">{t("modelBuilder.loadFailed")}</Alert>
      ) : !working.scope.deployedVersionId ? (
        <Alert severity="info">{t("modelDetails.noPublishedModel")}</Alert>
      ) : !working.ready ? (
        <Alert severity="info">{t("modelDetails.choosePublishedScope")}</Alert>
      ) : fields.every(({ rows }) => rows.length === 0) ? (
        <Alert severity="info">{t("modelDetails.noAttributes")}</Alert>
      ) : (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("modelDetails.colName")}</TableCell>
              <TableCell>{t("modelDetails.colKind")}</TableCell>
              <TableCell>{t("modelDetails.colDescription")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {fields.flatMap(({ kind, rows }) => rows.map((field) => (
              <TableRow key={field.id}>
                <TableCell>{"display_name" in field && field.display_name ? field.display_name : field.name}</TableCell>
                <TableCell>{kind}</TableCell>
                <TableCell><bdi>{field.description}</bdi></TableCell>
              </TableRow>
            )))}
          </TableBody>
        </Table>
      )}
    </Stack>
  );
}
