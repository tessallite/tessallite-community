import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import api from "../../api/client";
import { useProjects } from "../../api/hooks";

type GitSettings = {
  remote_url: string | null;
  has_token: boolean;
  branch?: string;
  /** project scope only: "project" (own remote) or "tenant" (the default in use). */
  source?: "project" | "tenant" | null;
};

type GitTestResult = {
  success: boolean;
  message: string;
};

/** Tenant default (no project) or one project's own remote (Lane 9). */
function gitSettingsApi(projectId?: string) {
  const base = projectId
    ? `/api/v1/projects/${encodeURIComponent(projectId)}/git-settings`
    : "/api/v1/tenants/me/git-settings";
  return {
    get: () => api.get<GitSettings>(base).then((r) => r.data),
    save: (data: { remote_url: string; branch?: string; token?: string | null }) =>
      api.put<GitSettings>(base, data).then((r) => r.data),
    remove: () => api.delete(base).then(() => undefined),
    test: () => api.post<GitTestResult>(`${base}/test`).then((r) => r.data),
  };
}

export default function GitSettingsPanel({ projectId }: { projectId?: string } = {}) {
  const t = useT();
  const qc = useQueryClient();
  const client = gitSettingsApi(projectId);
  const queryKey = ["git-settings", projectId ?? "tenant"];
  const [url, setUrl] = useState("");
  const [branch, setBranch] = useState("main");
  const [token, setToken] = useState("");
  const [dirty, setDirty] = useState(false);
  const [testResult, setTestResult] = useState<GitTestResult | null>(null);

  const settingsQ = useQuery({ queryKey, queryFn: client.get });
  // A project still on the tenant default shows empty fields: saving creates its own remote.
  const usesTenantDefault = Boolean(projectId) && settingsQ.data?.source === "tenant";

  useEffect(() => {
    if (settingsQ.data && !dirty) {
      setUrl(usesTenantDefault ? "" : settingsQ.data.remote_url ?? "");
      setBranch(usesTenantDefault ? "main" : settingsQ.data.branch ?? "main");
    }
  }, [settingsQ.data, dirty, usesTenantDefault]);

  const saveMut = useMutation({
    mutationFn: () =>
      client.save({
        remote_url: url,
        branch: branch || "main",
        token: token || undefined,
      }),
    onSuccess: () => {
      setDirty(false);
      setToken("");
      qc.invalidateQueries({ queryKey: ["git-settings"] });
    },
  });

  const removeMut = useMutation({
    mutationFn: client.remove,
    onSuccess: () => {
      setDirty(false);
      qc.invalidateQueries({ queryKey: ["git-settings"] });
    },
  });

  const testMut = useMutation({
    mutationFn: client.test,
    onSuccess: (data) => setTestResult(data),
  });

  if (settingsQ.isLoading) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  return (
    <Box sx={{ maxWidth: 600, py: 2 }}>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 2 }}>
        <Typography variant="h6">{t("git.sectionTitle")}</Typography>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        {t(projectId ? "git.projectDescription" : "git.sectionDescription")}
      </Typography>
      {usesTenantDefault && settingsQ.data?.remote_url && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {t("git.usingTenantDefault", { url: settingsQ.data.remote_url })}
        </Alert>
      )}

      <Stack spacing={2}>
        <TextField
          label={t("git.remoteUrl")}
          placeholder={t("git.remoteUrlPlaceholder")}
          value={url}
          onChange={(e) => {
            setUrl(e.target.value);
            setDirty(true);
          }}
          fullWidth
          size="small"
        />
        <TextField
          label={t("git.branch")}
          value={branch}
          onChange={(e) => {
            setBranch(e.target.value);
            setDirty(true);
          }}
          fullWidth
          size="small"
        />
        <TextField
          label={t("git.token")}
          placeholder={t("git.tokenPlaceholder")}
          value={token}
          onChange={(e) => {
            setToken(e.target.value);
            setDirty(true);
          }}
          type="password"
          fullWidth
          size="small"
          helperText={
            settingsQ.data?.has_token && !token && !usesTenantDefault
              ? t("git.tokenSaved")
              : undefined
          }
        />

        <Stack direction="row" spacing={1}>
          <Button
            variant="contained"
            size="small"
            onClick={() => saveMut.mutate()}
            disabled={!dirty || saveMut.isPending}
          >
            {saveMut.isPending ? <CircularProgress size={16} /> : t("git.save")}
          </Button>
          <Button
            variant="outlined"
            size="small"
            onClick={() => {
              setTestResult(null);
              testMut.mutate();
            }}
            disabled={testMut.isPending || !settingsQ.data?.remote_url}
          >
            {testMut.isPending ? (
              <CircularProgress size={16} />
            ) : (
              t("git.testConnection")
            )}
          </Button>
          {projectId && settingsQ.data?.source === "project" && (
            <Button
              variant="text"
              size="small"
              onClick={() => removeMut.mutate()}
              disabled={removeMut.isPending}
            >
              {t("git.useTenantDefault")}
            </Button>
          )}
        </Stack>

        {testResult && (
          <Alert severity={testResult.success ? "success" : "error"}>
            {testResult.success
              ? t("git.testSuccess")
              : t("git.testFailed", { error: testResult.message })}
          </Alert>
        )}

        {saveMut.isError && (
          <Alert severity="error">
            {t("git.saveFailed")}
          </Alert>
        )}
      </Stack>
    </Box>
  );
}

/** Tenant Admin → Git: the tenant default, or one project's own remote. */
export function GitSettingsByScope() {
  const t = useT();
  const projects = useProjects();
  const [scope, setScope] = useState("");
  return (
    <Box>
      <TextField
        select
        size="small"
        label={t("git.scope")}
        value={scope}
        onChange={(e) => setScope(e.target.value)}
        sx={{ minWidth: 280, mt: 2 }}
      >
        <MenuItem value="">{t("git.scopeTenantDefault")}</MenuItem>
        {(projects.data ?? []).map((p) => (
          <MenuItem key={p.id} value={p.id}>
            {p.display_name}
          </MenuItem>
        ))}
      </TextField>
      <GitSettingsPanel key={scope || "tenant"} projectId={scope || undefined} />
    </Box>
  );
}
