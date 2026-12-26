import { useMemo } from "react";
import { useParams } from "react-router-dom";
import { useMutation } from "@tanstack/react-query";
import { Alert, Box, Button, CircularProgress, Typography } from "@mui/material";
import DownloadIcon from "@mui/icons-material/Download";
import { useLineage, useDataTags } from "../../api/hooks";
import { downloadModelBundle, importExportApi } from "../../api/importExportApi";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";
import LineageGraph from "../LineageGraph";

export default function LineagePanel() {
  const t = useT();
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();

  const lineage = useLineage(projectId!, modelId!);
  const dataTags = useDataTags(projectId!, modelId!);

  const taggedColumnIds = useMemo(
    () => new Set((dataTags.data ?? []).flatMap((tag) => tag.columns.map((col) => col.column_id))),
    [dataTags.data],
  );

  const exportModel = useMutation({
    mutationFn: async () => downloadModelBundle(await importExportApi.exportModel(projectId!, modelId!)),
  });

  if (lineage.isLoading) return <CircularProgress size={20} />;

  if (lineage.isError) {
    return <Alert severity="error">{t("lineage.failedToLoad")}</Alert>;
  }

  if (!lineage.data || lineage.data.nodes.length === 0) {
    return (
      <Alert severity="info">
        {t("lineage.noDataMessage")}
      </Alert>
    );
  }

  return (
    <Box>
      <Box display="flex" mb={1} gap={1}>
        {[
          { color: "#e3f2fd", border: "#1976d2", labelKey: "lineage.nodeTypeSource" },
          { color: "#e8f5e9", border: "#388e3c", labelKey: "lineage.nodeTypeSemantic" },
          { color: "#f3e5f5", border: "#7c4dff", labelKey: "lineage.nodeTypeAggregate" },
          { color: "#fff3e0", border: "#ef6c00", labelKey: "lineage.nodeTypeTarget" },
        ].map(({ color, border, labelKey }) => (
          <Box
            key={labelKey}
            sx={{
              px: 1,
              py: 0.25,
              borderRadius: 1,
              bgcolor: color,
              border: `1px solid ${border}`,
              fontSize: 11,
            }}
          >
            {t(labelKey)}
          </Box>
        ))}
      </Box>
      {dataTags.isError && <Alert severity="warning">{t("lineage.tagsUnavailable")}</Alert>}
      {lineage.data.unresolved && <Alert severity="warning">{t("lineage.unresolved")}</Alert>}
      <LineageGraph data={lineage.data} taggedColumnIds={taggedColumnIds} />
      {exportModel.isError && (
        <Alert severity="error">{extractApiError(exportModel.error, t("exportDialog.exportFailed"))}</Alert>
      )}
      <Box display="flex" alignItems="center" mt={1} gap={1}>
        <Typography variant="caption" color="text.secondary" flexGrow={1}>
          {t("lineage.nodesEdgesCount", {
            nodes: t("lineage.nodesCount", { count: lineage.data.nodes.length }),
            edges: t("lineage.edgesCount", { count: lineage.data.edges.length }),
          })}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          startIcon={<DownloadIcon />}
          onClick={() => exportModel.mutate()}
          disabled={exportModel.isPending}
        >
          {t("lineage.exportJsonButton")}
        </Button>
      </Box>
    </Box>
  );
}
