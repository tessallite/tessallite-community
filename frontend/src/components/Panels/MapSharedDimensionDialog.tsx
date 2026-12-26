// Map a shared (conformed) dimension that is bound in another model into this model
// (revival plan Lane 4). The service ranks this model's dimensions on data evidence:
// key type, share of values found in the other model, hierarchy level. A similar
// name is shown as a hint only. The modeller picks one and the fact group it serves.
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Typography,
} from "@mui/material";

import { conformedDimensionsApi } from "../../api/client";
import type { ConformedDimension, ConformedDimensionCandidate, FactGroup } from "../../api/types";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";

interface Props {
  projectId: string;
  modelId: string;
  identity: ConformedDimension | null;
  groups: FactGroup[];
  bindingOptions?: Record<string, string[]>;
  bindingOptionsError: boolean;
  allowsDimension: (id: string) => boolean;
  onClose: () => void;
}

function Evidence({ candidate }: { candidate: ConformedDimensionCandidate }) {
  const t = useT();
  const parts: string[] = [
    candidate.type_match ? t("conformed.evidenceTypeMatch") : t("conformed.evidenceTypeMismatch"),
  ];
  if (candidate.overlap != null) {
    parts.push(t("conformed.evidenceOverlap", {
      percent: Math.round(candidate.overlap * 100),
      matched: candidate.matched_values ?? 0,
      sampled: candidate.sampled_values ?? 0,
    }));
  } else if (candidate.type_match) {
    parts.push(t("conformed.evidenceUnmeasured"));
  }
  if (candidate.level_match != null) {
    parts.push(candidate.level_match ? t("conformed.evidenceSameLevel") : t("conformed.evidenceOtherLevel"));
  }
  return (
    <Typography variant="caption" color="text.secondary" display="block">
      {parts.join(" · ")}
    </Typography>
  );
}

export default function MapSharedDimensionDialog({
  projectId, modelId, identity, groups, bindingOptions, bindingOptionsError, allowsDimension, onClose,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const [dimensionId, setDimensionId] = useState("");
  const [factGroupId, setFactGroupId] = useState("");
  const [error, setError] = useState<string | null>(null);
  // Bug-10531: the dialog stays mounted between openings, so a new (or
  // reopened) shared dimension starts with an empty selection.
  useEffect(() => {
    setDimensionId("");
    setFactGroupId("");
    setError(null);
  }, [identity?.id]);
  const candidates = useQuery({
    queryKey: ["conformedDimensionCandidates", projectId, modelId, identity?.id],
    queryFn: ({ signal }) => conformedDimensionsApi.candidates(projectId, modelId, identity!.id, signal),
    enabled: !!identity,
    retry: false,
  });
  const mapMut = useMutation({
    mutationFn: () =>
      conformedDimensionsApi.addBinding(projectId, modelId, identity!.id, {
        fact_group_id: factGroupId,
        dimension_id: dimensionId,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["conformedDimensions", projectId, modelId] });
      onClose();
    },
    onError: (cause) => setError(extractApiError(cause, t("conformed.saveError"))),
  });
  const data = candidates.data;
  const isEligible = (candidate: ConformedDimensionCandidate, groupId: string) =>
    candidate.type_match && allowsDimension(candidate.dimension_id)
    && Boolean(bindingOptions?.[groupId]?.includes(candidate.dimension_id));
  const allowedCandidates = factGroupId
    ? data?.candidates.filter((candidate) => bindingOptions?.[factGroupId]?.includes(candidate.dimension_id))
    : data?.candidates;
  const selected = data?.candidates.find((candidate) => candidate.dimension_id === dimensionId);

  return (
    <Dialog open={!!identity} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{t("conformed.mapTitle", { name: identity?.owner_model_slug ? `${identity.owner_model_slug}.${identity.display_name || identity.name}` : identity?.display_name || identity?.name || "" })}</DialogTitle>
      <DialogContent>
        {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
        {bindingOptionsError && <Alert severity="error">{t("conformed.bindingOptionsError")}</Alert>}
        {candidates.isLoading && <CircularProgress size={20} />}
        {candidates.isError && (
          <Alert severity="warning">{extractApiError(candidates.error, t("conformed.candidatesError"))}</Alert>
        )}
        {data && (
          <>
            <Typography variant="body2" sx={{ mb: 1 }}>
              {t("conformed.mapReference", { dimension: data.reference_dimension_name, column: data.reference_column_name })}
            </Typography>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
              {t("conformed.mapRankHelp")}
            </Typography>
            {allowedCandidates?.length === 0 && (
              <Typography variant="body2" color="text.secondary">{t("conformed.noCandidates")}</Typography>
            )}
            <RadioGroup value={dimensionId} onChange={(event) => setDimensionId(event.target.value)}>
              {allowedCandidates?.map((candidate) => (
                <FormControlLabel
                  key={candidate.dimension_id}
                  value={candidate.dimension_id}
                  control={<Radio size="small" />}
                  disabled={factGroupId
                    ? !isEligible(candidate, factGroupId)
                    : !groups.some((group) => isEligible(candidate, group.id))}
                  label={
                    <Box sx={{ py: 0.5 }}>
                      <Typography variant="body2">
                        {candidate.dimension_name} · {candidate.column_name}
                        {candidate.name_hint && (
                          <Chip size="small" variant="outlined" label={t("conformed.nameHint")} sx={{ ml: 1 }} />
                        )}
                      </Typography>
                      <Evidence candidate={candidate} />
                    </Box>
                  }
                />
              ))}
            </RadioGroup>
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("conformed.factGroup")}</InputLabel>
              <Select inputProps={{ "aria-label": t("conformed.factGroup") }} value={factGroupId} label={t("conformed.factGroup")} onChange={(event) => {
                const groupId = event.target.value;
                setFactGroupId(groupId);
                if (selected && !isEligible(selected, groupId)) setDimensionId("");
              }}>
                {groups.map((group) => <MenuItem key={group.id} value={group.id}>{group.name}</MenuItem>)}
              </Select>
            </FormControl>
          </>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>{t("common.cancel")}</Button>
        <Button
          variant="contained"
          disabled={!selected || !isEligible(selected, factGroupId) || mapMut.isPending}
          onClick={() => mapMut.mutate()}
        >
          {mapMut.isPending ? <CircularProgress size={16} /> : t("conformed.mapConfirm")}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
