import { useEffect, useState, type FormEvent } from "react";
import { isAxiosError } from "axios";
import { Alert, Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle, TextField } from "@mui/material";
import { useNavigate } from "react-router-dom";
import { authApi } from "../api/client";
import { clearSession, useSessionGuard } from "../api/auth";
import { meetsPasswordPolicy, showsPasswordPolicyError } from "../auth/passwordPolicy";
import { useT } from "../i18n";

export default function ChangePasswordDialog({ onClose }: { onClose: () => void }) {
  const t = useT();
  const navigate = useNavigate();
  const isCurrent = useSessionGuard();
  const [local, setLocal] = useState<boolean>();
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const mismatch = confirm !== "" && confirm !== password;
  const ready = local && current && meetsPasswordPolicy(password) && password === confirm && !saving;

  useEffect(() => {
    let active = true;
    authApi.me().then((user) => {
      if (active) setLocal(user.auth_source === "local");
    }).catch(() => {
      if (active) setError("passwordChange.failed");
    });
    return () => { active = false; };
  }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || !isCurrent()) return;
    setSaving(true);
    setError("");
    try {
      await authApi.changePassword(current, password);
      if (!isCurrent()) return;
      clearSession();
      navigate("/login", { replace: true, flushSync: true });
    } catch (failure) {
      const response = isAxiosError(failure) ? failure.response : undefined;
      const status = response?.status;
      setError(response?.data?.detail === "incorrect_current_password" ? "passwordChange.wrong"
        : status === 400 || status === 422 ? "passwordChange.invalid"
        : status === 429 ? "login.tooMany" : "passwordChange.failed");
      setSaving(false);
    }
  }

  return (
    <Dialog open onClose={saving ? undefined : onClose} fullWidth maxWidth="xs">
      <form onSubmit={submit}>
        <DialogTitle>{t("passwordChange.title")}</DialogTitle>
        <DialogContent>
          {local === undefined && !error && <CircularProgress size={24} aria-label={t("passwordChange.title")} />}
          {local === false && <Alert severity="info">{t("passwordChange.external")}</Alert>}
          {local && <>
            <Alert severity="info">{t("passwordChange.notice")}</Alert>
            <TextField fullWidth required margin="normal" type="password" autoComplete="current-password"
              label={t("passwordChange.current")} value={current} onChange={(e) => setCurrent(e.target.value)} />
            <TextField fullWidth required margin="normal" type="password" autoComplete="new-password"
              label={t("passwordChange.next")} value={password} onChange={(e) => setPassword(e.target.value)}
              error={showsPasswordPolicyError(password)} helperText={t("errors.form.passwordComplexity")} />
            <TextField fullWidth required margin="normal" type="password" autoComplete="new-password"
              label={t("passwordChange.confirm")} value={confirm} onChange={(e) => setConfirm(e.target.value)}
              error={mismatch} helperText={mismatch && t("passwordChange.mismatch")} />
          </>}
          {error && <Alert severity="error">{t(error)}</Alert>}
        </DialogContent>
        <DialogActions>
          <Button disabled={saving} onClick={onClose}>{t("common.cancel")}</Button>
          {local && <Button type="submit" disabled={!ready}>{t("passwordChange.title")}</Button>}
        </DialogActions>
      </form>
    </Dialog>
  );
}
