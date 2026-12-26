import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Button, Stack, Table, TableBody, TableCell, TableContainer, TableHead, TableRow,
} from "@mui/material";
import { useSessionGuard } from "../../api/auth";
import { optimizerApiClient } from "../../api/client";
import { useT } from "../../i18n";

interface Props {
  projectId: string;
  modelId: string;
  tenantId: string;
  sweepRunning: boolean;
}

export default function DemandCandidates({ projectId, modelId, tenantId, sweepRunning }: Props) {
  const [open, setOpen] = useState(false);
  const t = useT();
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const queryKey = ["demand-candidates", tenantId, projectId, modelId];
  const preview = useQuery({
    queryKey,
    queryFn: ({ signal }) => optimizerApiClient.getCandidates(modelId, signal),
    enabled: open,
    retry: false,
  });
  const dismissal = useMutation({
    // The candidate is checked again from the workload scope it was planned from.
    mutationFn: ({ candidateId, personaId }: { candidateId: string; personaId: string | null }) =>
      optimizerApiClient.dismissCandidate(modelId, candidateId, personaId),
    async onSuccess() {
      if (!isCurrentSession()) return;
      await Promise.all([
        qc.invalidateQueries({ queryKey }),
        qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] }),
      ]);
    },
  });
  const canAct = !sweepRunning && !preview.isFetching && !dismissal.isPending;
  const plan = preview.isError ? undefined : preview.data;
  return (
    <Stack spacing={1} alignItems="stretch">
      <Button
        size="small"
        sx={{ alignSelf: "flex-start" }}
        disabled={!canAct}
        onClick={() => {
          dismissal.reset();
          if (open) void preview.refetch();
          else setOpen(true);
        }}
      >
        {t(open ? "smartBuilder.demand.refresh" : "smartBuilder.demand.preview")}
      </Button>
      {open && preview.isFetching && <span role="status">{t("smartBuilder.checking")}</span>}
      {open && preview.isError && <Alert severity="error">{t("smartBuilder.demand.previewFailed")}</Alert>}
      {dismissal.isError && <Alert severity="error">
        {t("smartBuilder.demand.dismissFailed")}
      </Alert>}
      {dismissal.isSuccess && <Alert severity="success">{t("smartBuilder.demand.dismissed")}</Alert>}
      {open && plan?.planning_reason && <Alert severity="warning">
        {t(`smartBuilder.demand.reason.${plan.planning_reason}`)}
      </Alert>}
      {open && plan && !plan.planning_reason && plan.candidates.length === 0 && (
        <span>{t("smartBuilder.demand.empty")}</span>
      )}
      {open && plan && plan.candidates.length > 0 && (
        <TableContainer>
          <Table size="small" aria-label={t("smartBuilder.demand.preview")}>
            <TableHead><TableRow>
              <TableCell>{t("smartBuilder.demand.grain")}</TableCell>
              <TableCell>{t("smartBuilder.demand.measures")}</TableCell>
              <TableCell>{t("smartBuilder.demand.build")}</TableCell>
              <TableCell />
            </TableRow></TableHead>
            <TableBody>{plan.candidates.map((candidate) => {
              const grain = candidate.grain.join(", ") || t("smartBuilder.demand.grandTotal");
              const label = (names: string[]) => names.map((measure) =>
                measure === "__row_count" ? t("smartBuilder.demand.rowCount") : measure).join(", ");
              const measures = label(candidate.effective_measures);
              const widened = candidate.effective_measures.some((name) => !candidate.measures.includes(name));
              return (
                <TableRow key={candidate.candidate_id}>
                  <TableCell>
                    {candidate.fact_group_label && <strong>{candidate.fact_group_label} · </strong>}
                    {grain}
                  </TableCell>
                  <TableCell>
                    {measures}
                    {widened && (
                      <div>{t("smartBuilder.demand.requested", { measures: label(candidate.measures) })}</div>
                    )}
                  </TableCell>
                  <TableCell>{t(candidate.reserve ? "smartBuilder.demand.reserve" : "smartBuilder.demand.automatic")}</TableCell>
                  <TableCell>
                    <Button
                      size="small"
                      disabled={!canAct}
                      aria-label={t("smartBuilder.demand.dismissGrain", {
                        grain: [candidate.fact_group_label, grain].filter(Boolean).join(" · "),
                        measures,
                      })}
                      onClick={() => dismissal.mutate({
                        candidateId: candidate.candidate_id, personaId: plan.persona_id,
                      })}
                    >
                      {t("smartBuilder.demand.dismiss")}
                    </Button>
                  </TableCell>
                </TableRow>
              );
            })}</TableBody>
          </Table>
        </TableContainer>
      )}
    </Stack>
  );
}
