import { useState } from "react";
import {
  Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle,
  List, ListItem, ListItemText, TextField, Typography,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { sourceUpdateTokensApi } from "../../api/client";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { useT } from "../../i18n";
import { useConfirm } from "../Confirm";

export default function SourceUpdateTokens() {
  const t = useT();
  const confirm = useConfirm();
  const queryClient = useQueryClient();
  const queryKey = ["source-update-tokens", safeLocalGet("tenant_id", "")];
  const [label, setLabel] = useState("");
  const [secret, setSecret] = useState<string | null>(null);
  const tokens = useQuery({ queryKey, queryFn: sourceUpdateTokensApi.list });
  const create = useMutation({
    mutationFn: async (pipelineLabel: string) => {
      const { token } = await sourceUpdateTokensApi.create(pipelineLabel);
      setSecret(token);
    },
    onSuccess: () => {
      setLabel("");
      void queryClient.invalidateQueries({ queryKey });
    },
  });
  const revoke = useMutation({
    mutationFn: sourceUpdateTokensApi.revoke,
    onSuccess: () => void queryClient.invalidateQueries({ queryKey }),
  });

  return (
    <Box component="section" sx={{ mt: 4 }}>
      <Typography component="h2" variant="h6">{t("sourceUpdateTokens.title")}</Typography>
      <Typography variant="body2" sx={{ mb: 2 }}>{t("sourceUpdateTokens.description")}</Typography>
      {(tokens.isError || create.isError || revoke.isError) && (
        <Alert severity="error" sx={{ mb: 2 }}>{t("sourceUpdateTokens.requestFailed")}</Alert>
      )}
      <Box component="form" display="flex" gap={1} onSubmit={(event) => {
        event.preventDefault();
        if (label.trim() && !create.isPending) create.mutate(label.trim());
      }}>
        <TextField
          size="small" value={label} onChange={(event) => setLabel(event.target.value)}
          label={t("sourceUpdateTokens.label")} inputProps={{ maxLength: 255 }}
        />
        <Button type="submit" variant="contained" disabled={!label.trim() || create.isPending}>
          {t("accessTokens.generateButton")}
        </Button>
      </Box>
      <List>
        {tokens.data?.map((token) => (
          <ListItem key={token.id} disableGutters
            secondaryAction={!token.revoked_at && (
              <Button disabled={revoke.isPending} onClick={async () => {
                if (await confirm({
                  title: t("accessTokens.revokeConfirmTitle"),
                  message: t("sourceUpdateTokens.revokeConfirm", { label: token.label }),
                  confirmLabel: t("accessTokens.revokeButton"),
                  destructive: true,
                })) revoke.mutate(token.id);
              }}>{t("accessTokens.revokeButton")}</Button>
            )}
          >
            <ListItemText
              primary={token.label}
              secondary={t(token.revoked_at ? "accessTokens.statusRevoked" : "accessTokens.statusActive")}
            />
          </ListItem>
        ))}
      </List>
      {secret && (
        <Dialog open onClose={() => setSecret(null)} fullWidth maxWidth="sm">
          <DialogTitle>{t("sourceUpdateTokens.title")}</DialogTitle>
          <DialogContent>
            <Typography sx={{ mb: 2 }}>{t("sourceUpdateTokens.reveal")}</Typography>
            <TextField
              autoFocus fullWidth label={t("sourceUpdateTokens.token")}
              value={secret} InputProps={{ readOnly: true }}
              onFocus={(event) => event.target.select()}
            />
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setSecret(null)}>{t("accessTokens.doneButton")}</Button>
          </DialogActions>
        </Dialog>
      )}
    </Box>
  );
}
