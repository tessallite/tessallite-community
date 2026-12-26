import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Box, Button, CircularProgress, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { optimizerApiClient } from "../../api/client";
import { useT } from "../../i18n";

export default function PocketDemandDiagnostics({ modelId }: { modelId: string }) {
  const t = useT();
  const [requestedModel, setRequestedModel] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["pocket-candidates", modelId],
    queryFn: () => optimizerApiClient.getPocketCandidates(modelId),
    enabled: requestedModel === modelId,
    retry: false,
  });
  return <Box sx={{ mb: 2 }}>
    <Typography variant="subtitle2">{t("pocketDemand.title")}</Typography>
    <Typography variant="caption" color="text.secondary">{t("pocketDemand.description")}</Typography>
    <Box sx={{ my: 1 }}>
      <Button size="small" disabled={query.isFetching} onClick={() => {
        if (requestedModel === modelId) query.refetch();
        else setRequestedModel(modelId);
      }}>{t("pocketDemand.evaluate")}</Button>
      {query.isFetching && <CircularProgress size={16} />}
    </Box>
    {query.error && <Alert severity="error">{t("pocketDemand.failed")}</Alert>}
    {query.data && <Table size="small" aria-label={t("pocketDemand.title")}>
      <TableHead><TableRow>
        <TableCell>{t("pocketDemand.decision")}</TableCell>
        <TableCell>{t("pocketTables.suggestions.tableDemand")}</TableCell>
        <TableCell>{t("pocketTables.suggestions.tableRows")}</TableCell>
        <TableCell>{t("pocketDemand.explanation")}</TableCell>
      </TableRow></TableHead>
      <TableBody>{query.data.items.map((item, index) => <TableRow key={`${item.query_fingerprint}:${index}`}>
        <TableCell>{reasonLabel(item.reason_code, t)}</TableCell>
        <TableCell>{item.demand_count ?? "—"}</TableCell>
        <TableCell>{item.avg_rows ?? "—"}</TableCell>
        <TableCell>{item.detail}</TableCell>
      </TableRow>)}</TableBody>
    </Table>}
  </Box>;
}

function reasonLabel(reason: string, t: ReturnType<typeof useT>) {
  const key = `pocketTables.suggestions.reason.${reason.toLowerCase().replace(/-/g, "_")}`;
  const label = t(key);
  return label === key ? t("pocketDemand.unknownReason") : label;
}
