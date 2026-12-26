import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Box, Button, Checkbox, CircularProgress, Dialog, DialogActions,
  DialogContent, DialogTitle, FormControlLabel, MenuItem, Stack, TextField, Typography,
} from "@mui/material";
import { glossaryApi } from "../../api/client";
import type { PublicGlossaryPolicy } from "../../api/types";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";

interface Props {
  projectId: string;
  modelId: string;
  principalKey?: string | null;
  onClose: () => void;
  onSaved: () => void;
}

export default function PublicGlossaryPolicyDialog({ projectId, modelId, principalKey, onClose, onSaved }: Props) {
  const t = useT();
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<PublicGlossaryPolicy | null>(null);
  const queryKey = ["public-glossary-policy", projectId, modelId, principalKey];
  const policy = useQuery({
    queryKey,
    queryFn: () => glossaryApi.publicPolicy(projectId, modelId),
    refetchOnMount: "always",
  });
  const save = useMutation({
    mutationFn: (value: PublicGlossaryPolicy) => glossaryApi.setPublicPolicy(projectId, modelId, value),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey }),
  });
  const settings = policy.data;
  const selected = draft ?? settings;
  const audience = settings?.audiences.find(({ id }) => id === selected?.persona_id)?.id ?? "";
  const close = () => {
    if (!save.isPending) onClose();
  };

  function submit() {
    if (!settings || !selected) return;
    const standaloneClearances = Object.fromEntries(settings.standalone_entries
      .filter(({ id, clearance }) => selected.standalone_clearances[id] === clearance)
      .map(({ id, clearance }) => [id, clearance]));
    save.mutate({ persona_id: audience || null, standalone_clearances: standaloneClearances }, { onSuccess: onSaved });
  }

  return (
    <Dialog open onClose={close} fullWidth maxWidth="sm" aria-labelledby="public-glossary-policy-title">
      <DialogTitle id="public-glossary-policy-title">{t("glossary.publicPolicyTitle")}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <Typography variant="body2">{t("glossary.publicPolicyHelp")}</Typography>
          {policy.isFetching && <CircularProgress size={24} aria-label={t("glossary.publicPolicyTitle")} />}
          {policy.isError && <Alert severity="error">{t("glossary.publicPolicyLoadFailed")}</Alert>}
          {save.isError && (
            <Alert severity="error">{extractApiError(save.error, t("glossary.publicPolicySaveFailed"))}</Alert>
          )}
          {settings && selected && !policy.isError && (
            <>
              <TextField
                select
                label={t("glossary.publicAudience")}
                value={audience}
                disabled={policy.isFetching || save.isPending}
                onChange={(event) => setDraft({
                  persona_id: event.target.value || null,
                  standalone_clearances: selected.standalone_clearances,
                })}
              >
                <MenuItem value="">{t("glossary.publicAudienceNone")}</MenuItem>
                {settings.audiences.map(({ id, label }) => <MenuItem key={id} value={id}>{label}</MenuItem>)}
              </TextField>
              <Box component="fieldset" sx={{ m: 0 }}>
                <legend>{t("glossary.publicStandaloneEntries")}</legend>
                {settings.standalone_entries.length === 0 && (
                  <Typography variant="body2">{t("glossary.publicStandaloneEmpty")}</Typography>
                )}
                <Stack>
                  {settings.standalone_entries.map(({ id, label, definition, translations, clearance }) => (
                    <FormControlLabel key={id} label={
                      <>
                        <Typography component="span" display="block">{label}</Typography>
                        <Typography component="span" display="block" variant="body2" color="text.secondary">
                          {definition}
                        </Typography>
                        {Object.entries(translations).map(([locale, text]) => (
                          <Typography key={locale} component="span" display="block" variant="body2" color="text.secondary" dir="auto">
                            {`${t(`i18n.${locale}`)}: ${[text.term, text.definition].filter(Boolean).join(" - ")}`}
                          </Typography>
                        ))}
                      </>
                    } control={
                      <Checkbox
                        disabled={policy.isFetching || save.isPending}
                        checked={selected.standalone_clearances[id] === clearance}
                        onChange={(_, checked) => {
                          const next = { ...selected.standalone_clearances };
                          if (checked) next[id] = clearance;
                          else delete next[id];
                          setDraft({ persona_id: audience || null, standalone_clearances: next });
                        }}
                      />
                    } />
                  ))}
                </Stack>
              </Box>
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={close} disabled={save.isPending}>{t("common.cancel")}</Button>
        <Button variant="contained" onClick={submit}
          disabled={!settings || policy.isFetching || policy.isError || save.isPending}>
          {t("common.save")}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
