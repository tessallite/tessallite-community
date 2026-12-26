import tokenOptions from "./embedTokenOptions.json";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Alert, Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle,
  FormControlLabel, MenuItem, Stack, TextField, Typography,
} from "@mui/material";
import { embedTokensApi, modelsApi, personasApi, projectsApi } from "../../api/client";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";
import { useSessionGuard } from "../../api/auth";

interface Props {
  tenantId: string;
  onClose: () => void;
  onIssued: () => void;
}

export default function IssueEmbedToken({ tenantId, onClose, onIssued }: Props) {
  const t = useT();
  const current = useSessionGuard();
  const [identity, setIdentity] = useState("");
  const [project, setProject] = useState("");
  const [model, setModel] = useState("");
  const [persona, setPersona] = useState("");
  const [agentPersona, setAgentPersona] = useState("");
  const [capabilities, setCapabilities] = useState<string[]>([]);
  const [minutes, setMinutes] = useState("");
  const [role, setRole] = useState("");
  const [groups, setGroups] = useState("");
  const [claims, setClaims] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [issued, setIssued] = useState<{ token: string; mappingIdentity: string } | null>(null);

  const projects = useQuery({ queryKey: ["embed-projects", tenantId], queryFn: projectsApi.list });
  const models = useQuery({
    queryKey: ["embed-models", tenantId, project],
    queryFn: () => modelsApi.list(project),
    enabled: Boolean(project),
  });
  const personas = useQuery({
    queryKey: ["embed-personas", tenantId, project, model],
    queryFn: () => personasApi.list(project, model),
    enabled: Boolean(model),
  });
  const lifetime = Number(minutes);
  const validLifetime = Number.isInteger(lifetime) && lifetime >= tokenOptions.minMinutes && lifetime <= tokenOptions.maxMinutes;
  const loadError = projects.error ?? models.error ?? personas.error;

  async function issue() {
    if (pending || !current() || !validLifetime) return;
    let attributes;
    try {
      attributes = claims.trim() ? JSON.parse(claims) : undefined;
      if (attributes !== undefined && (!attributes || typeof attributes !== "object" || Array.isArray(attributes))) {
        throw new Error();
      }
    } catch {
      setError(t("embedTokens.claimsError"));
      return;
    }
    const subject = {
      ...(role.trim() && { role: role.trim() }),
      ...(groups.trim() && { groups: groups.split(",").map((g) => g.trim()).filter(Boolean) }),
      ...(attributes && { claims: attributes }),
    };
    setPending(true);
    setError("");
    try {
      // Keep the one-time value out of the shared query and mutation caches.
      const result = await embedTokensApi.mint({
        tenant_id: tenantId, user_identity: identity.trim(),
        project_ids: [project], model_ids: model ? [model] : undefined,
        persona_id: persona || undefined, project_persona_id: agentPersona.trim() || undefined,
        capabilities, expiry_minutes: lifetime,
        rls: Object.keys(subject).length ? subject : undefined,
      });
      if (current()) {
        setIssued({ token: result.token, mappingIdentity: result.scope.mapping_identity });
        onIssued();
      }
    } catch (err) {
      setError(extractApiError(err, t("embedTokens.issueFailed")));
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open fullWidth aria-labelledby="issue-token-title">
      <DialogTitle id="issue-token-title">{t("embedTokens.issue")}</DialogTitle>
      <DialogContent>
        {issued ? <>
          <Alert severity="info">{t("embedTokens.once")}</Alert>
          <TextField fullWidth multiline value={issued.token} label={t("embedTokens.token")}
            InputProps={{ readOnly: true }} onFocus={(e) => e.target.select()} margin="normal" />
          <TextField fullWidth multiline value={issued.mappingIdentity} label={t("embedTokens.mappingIdentity")}
            helperText={t("embedTokens.mappingHelp")} InputProps={{ readOnly: true }}
            onFocus={(e) => e.target.select()} margin="normal" />
        </> : <Stack component="fieldset" disabled={pending} spacing={2} sx={{ border: 0, p: 0, pt: 1 }}>
          {loadError && <Alert severity="error">{extractApiError(loadError, t("embedTokens.scopeFailed"))}</Alert>}
          <TextField required label={t("embedTokens.user")} value={identity} onChange={(e) => setIdentity(e.target.value)} />
          <TextField required select label={t("embedTokens.project")} value={project}
            onChange={(e) => { setProject(e.target.value); setModel(""); setPersona(""); setAgentPersona(""); }}>
            {(projects.data ?? []).map((p) => <MenuItem key={p.id} value={p.id}>{p.display_name}</MenuItem>)}
          </TextField>
          <TextField select disabled={!project} label={t("embedTokens.model")} value={model}
            helperText={t("embedTokens.modelHelp")}
            onChange={(e) => { setModel(e.target.value); setPersona(""); }}>
            <MenuItem value="">{t("embedTokens.all")}</MenuItem>
            {(models.data ?? []).map((m) => <MenuItem key={m.id} value={m.id}>{m.display_name}</MenuItem>)}
          </TextField>
          <TextField select disabled={!model} label={t("embedTokens.persona")} value={persona}
            onChange={(e) => setPersona(e.target.value)}>
            <MenuItem value="">{t("embedTokens.none")}</MenuItem>
            {(personas.data ?? []).map((p) => <MenuItem key={p.id} value={p.id}>{p.name}</MenuItem>)}
          </TextField>
          <TextField label={t("embedTokens.agentPersona")} value={agentPersona} onChange={(e) => setAgentPersona(e.target.value)} />
          <Typography>{t("embedTokens.capabilities")}</Typography>
          <Stack direction="row">
            {tokenOptions.capabilities.map((cap) => (
              <FormControlLabel key={cap} label={t(`embedTokens.${cap}`)}
                control={<Checkbox checked={capabilities.includes(cap)} onChange={(_, checked) =>
                  setCapabilities(checked ? [...capabilities, cap] : capabilities.filter((c) => c !== cap))} />} />
            ))}
          </Stack>
          <TextField required type="number" label={t("embedTokens.minutes", {
            min: tokenOptions.minMinutes, max: tokenOptions.maxMinutes,
          })} value={minutes} error={Boolean(minutes) && !validLifetime}
            inputProps={{ min: tokenOptions.minMinutes, max: tokenOptions.maxMinutes }}
            onChange={(e) => setMinutes(e.target.value)} />
          <Typography>{t("embedTokens.subject")}</Typography>
          <TextField label={t("embedTokens.role")} value={role} onChange={(e) => setRole(e.target.value)} />
          <TextField label={t("embedTokens.groups")} value={groups} onChange={(e) => setGroups(e.target.value)} />
          <TextField label={t("embedTokens.claims")} value={claims} onChange={(e) => setClaims(e.target.value)} />
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>}
      </DialogContent>
      <DialogActions>
        <Button disabled={pending} onClick={onClose}>{t(issued ? "common.close" : "common.cancel")}</Button>
        {!issued && <Button onClick={issue} disabled={pending || !tenantId || !identity.trim() || !project ||
          !validLifetime || !capabilities.length || Boolean(loadError) || models.isFetching || personas.isFetching}>
          {t("embedTokens.issue")}
        </Button>}
      </DialogActions>
    </Dialog>
  );
}
