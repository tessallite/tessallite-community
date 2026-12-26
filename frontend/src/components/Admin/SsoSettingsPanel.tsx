import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  FormHelperText,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { useSessionGuard } from "../../api/auth";
import { useFreshSettingsQuery } from "../Settings/useFreshSettingsQuery";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { ssoApi, type SsoConfig } from "../../api/client";
import HelpIconButton from "../HelpIconButton";
import XmlaWindowsSignInPanel from "./XmlaWindowsSignInPanel";
import { extractApiError } from "../../utils/extractApiError";

function asString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

type Section = "oidc" | "saml";

// Tenant overrides of what the identity provider's answer is read from; a
// blank value falls back to the deployment setting.
const PROVIDER_FIELDS: ReadonlyArray<{ section: Section; key: string; label: string }> = [
  { section: "oidc", key: "groups_claim", label: "sso.oidcGroupsClaim" },
  { section: "saml", key: "email_attribute", label: "sso.samlEmailAttribute" },
  { section: "saml", key: "display_name_attribute", label: "sso.samlDisplayNameAttribute" },
  { section: "saml", key: "groups_attribute", label: "sso.samlGroupsAttribute" },
  { section: "saml", key: "sp_entity_id", label: "sso.samlSpEntityId" },
];

// The roles the server accepts as the default of a new account.
const JIT_DEFAULT_ROLES = ["viewer", "model_viewer", "member", "model_technical"];

export default function SsoSettingsPanel() {
  const t = useT();
  const qc = useQueryClient();
  const current = useSessionGuard();
  const tenantId = safeLocalGet("tenant_id", "");
  const queryKey = useMemo(() => ["sso-config", tenantId], [tenantId]);
  const { query: configQ, ready, isWriteBlocked } = useFreshSettingsQuery(queryKey, ssoApi.getConfig);
  const backendsQ = useQuery({
    queryKey: ["sso-backends", tenantId],
    queryFn: () => ssoApi.getBackends(tenantId),
  });
  const [draft, setDraft] = useState<{
    issuer?: string; clientId?: string; metadataUrl?: string; jitDefaultRole?: string;
  }>({});
  const [clientSecret, setClientSecret] = useState("");
  const [fieldDraft, setFieldDraft] = useState<Record<string, string>>({});
  const [signinLink, setSigninLink] = useState<string | null>(null);
  const config = configQ.data;
  const storedField = (section: Section, key: string) => asString(config?.[section]?.[key]).trim();
  const fieldValue = (section: Section, key: string) => fieldDraft[`${section}.${key}`] ?? storedField(section, key);
  const changedFields = (section: Section) => Object.fromEntries(
    PROVIDER_FIELDS
      .filter((f) => f.section === section && fieldValue(section, f.key).trim() !== storedField(section, f.key))
      .map((f) => [f.key, fieldValue(section, f.key).trim()]),
  );
  const effective = config?.effective;
  const storedIssuer = effective?.issuer || asString(config?.oidc?.issuer);
  const storedClient = effective?.client_id || asString(config?.oidc?.client_id);
  const storedUrl = effective?.idp_metadata_url ?? asString(config?.saml?.idp_metadata_url);
  const issuer = draft.issuer ?? storedIssuer;
  const clientId = draft.clientId ?? storedClient;
  const metadataUrl = draft.metadataUrl ?? storedUrl;
  const oidcConfigured = Boolean(issuer.trim());
  const sameClient = issuer.trim() === storedIssuer && clientId.trim() === storedClient;
  const oidcChanged = !sameClient || Boolean(clientSecret.trim());
  const samlChanged = metadataUrl.trim() !== storedUrl;
  const oidcFields = changedFields("oidc");
  const samlFields = changedFields("saml");
  const fieldsChanged = Object.keys(oidcFields).length > 0 || Object.keys(samlFields).length > 0;
  const storedJitDefault = asString(config?.jit_default_role);
  const jitDefaultRole = draft.jitDefaultRole ?? storedJitDefault;
  const jitDefaultChanged = jitDefaultRole !== storedJitDefault;
  const secretSet = sameClient && !effective?.oidc_inherited && Boolean(config?.oidc?.client_secret_set);
  const secretRequired = oidcChanged && oidcConfigured && !secretSet;
  const incompleteClient = oidcChanged && (oidcConfigured
    ? !clientId.trim() || (secretRequired && !clientSecret.trim())
    : !storedIssuer && Boolean(clientId.trim() || clientSecret.trim()));

  const saveMut = useMutation({
    mutationKey: queryKey,
    mutationFn: (disableXml: boolean) => ssoApi.putConfig({
      ...((oidcChanged || Object.keys(oidcFields).length > 0) && { oidc: {
        ...(oidcChanged && {
          issuer: issuer.trim(),
          client_id: oidcConfigured ? clientId.trim() : "",
          ...(oidcConfigured && clientSecret.trim() && { client_secret: clientSecret.trim() }),
        }),
        ...oidcFields,
      } }),
      ...((disableXml || samlChanged || Object.keys(samlFields).length > 0) && { saml: {
        ...((disableXml || samlChanged) && { idp_metadata_url: disableXml ? "" : metadataUrl.trim() }),
        ...samlFields,
      } }),
      ...(!disableXml && jitDefaultChanged && { jit_default_role: jitDefaultRole || null }),
    }),
    onSuccess: (saved) => {
      if (!current()) return;
      qc.setQueryData(queryKey, saved);
      setDraft({});
      setFieldDraft({});
      setClientSecret("");
      qc.invalidateQueries({ queryKey: ["sso-backends"] });
    },
  });

  // The metadata reflects the saved settings, so unsaved SAML edits disable it.
  const metadataMut = useMutation({
    mutationFn: () => ssoApi.getSamlMetadata(),
    onSuccess: (blob) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "tessallite-saml-sp-metadata.xml";
      a.click();
      URL.revokeObjectURL(url);
    },
  });

  const providerFields = (section: Section) => PROVIDER_FIELDS.filter((f) => f.section === section).map((f) => (
    <TextField
      key={`${section}.${f.key}`}
      label={t(f.label)}
      value={fieldValue(section, f.key)}
      onChange={(e) => {
        setFieldDraft({ ...fieldDraft, [`${section}.${f.key}`]: e.target.value });
      }}
      fullWidth
      size="small"
      helperText={t("sso.deploymentDefaultHint")}
    />
  ));
  // Link writes share the settings writes' key, so each blocks the others
  // until it settles, and each updates the latest cached configuration.
  function setLinkState(signinLinkSet: boolean) {
    qc.setQueryData<SsoConfig>(queryKey, (latest) =>
      latest && { ...latest, signin_link_set: signinLinkSet });
  }
  const linkMut = useMutation({
    mutationKey: queryKey,
    mutationFn: () => ssoApi.createSigninLink(),
    onSuccess: (created) => {
      if (!current()) return;
      setSigninLink(`${window.location.origin}${created.path}`);
      setLinkState(true);
    },
  });
  const revokeLinkMut = useMutation({
    mutationKey: queryKey,
    mutationFn: () => ssoApi.revokeSigninLink(),
    onSuccess: () => {
      if (!current()) return;
      setSigninLink(null);
      setLinkState(false);
    },
  });
  // A link operation supersedes the outcome shown for the previous one.
  function changeLink(run: () => void) {
    if (isWriteBlocked()) return;
    linkMut.reset();
    revokeLinkMut.reset();
    run();
  }

  if (configQ.isError) {
    return <Alert severity="error">{extractApiError(configQ.error, t("sso.loadFailed"))}</Alert>;
  }
  if (!ready || !config) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  return (
    <Box sx={{ maxWidth: 640, py: 2 }}>
      <Typography variant="h6" sx={{ mb: 1 }}>
        {t("sso.panelTitle")}
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        {t("sso.panelHelp")}
      </Typography>

      <Stack component="fieldset" disabled={saveMut.isPending} sx={{ border: 0, p: 0 }} spacing={2}>
        <Typography>{t("sso.oidcStatus", { status: t(!effective?.oidc_enabled ? "sso.off" : effective.oidc_inherited ? "sso.deployment" : "sso.tenant") })}</Typography>
        <TextField
          label={t("sso.oidcIssuer")}
          value={issuer}
          onChange={(e) => {
            setDraft({ ...draft, issuer: e.target.value });
          }}
          fullWidth
          size="small"
        />
        <TextField
          label={t("sso.oidcClientId")}
          value={clientId}
          required={oidcConfigured}
          onChange={(e) => {
            setDraft({ ...draft, clientId: e.target.value });
          }}
          fullWidth
          size="small"
        />
        <TextField
          label={t("sso.oidcClientSecret")}
          value={clientSecret}
          required={secretRequired}
          onChange={(e) => {
            setClientSecret(e.target.value);
          }}
          type="password"
          autoComplete="new-password"
          fullWidth
          size="small"
          helperText={secretSet ? t("sso.secretAlreadySet") : t("sso.secretHint")}
        />
        {providerFields("oidc")}
        <Typography>{t("sso.samlStatus", { status: t(!effective?.saml_enabled ? "sso.off" : effective.saml_inherited ? "sso.deployment" : "sso.tenant") })}</Typography>
        {effective?.saml_enabled && !storedUrl && (
          <Button disabled={isWriteBlocked() || oidcChanged || samlChanged || fieldsChanged}
            onClick={() => { if (!isWriteBlocked()) saveMut.mutate(true); }}>{t("sso.disableXml")}</Button>
        )}
        <TextField
          label={t("sso.samlMetadataUrl")}
          value={metadataUrl}
          onChange={(e) => {
            setDraft({ ...draft, metadataUrl: e.target.value });
          }}
          fullWidth
          size="small"
        />
        {providerFields("saml")}
        {effective?.saml_enabled && (
          <Button
            size="small"
            sx={{ alignSelf: "flex-start" }}
            disabled={samlChanged || Object.keys(samlFields).length > 0 || metadataMut.isPending}
            onClick={() => metadataMut.mutate()}
          >
            {t("sso.downloadSpMetadata")}
          </Button>
        )}
        {metadataMut.isError && (
          <Alert severity="error">{extractApiError(metadataMut.error, t("sso.spMetadataFailed"))}</Alert>
        )}

        <FormControl fullWidth size="small">
          <InputLabel id="sso-jit-default-role" shrink>{t("sso.jitDefaultRole")}</InputLabel>
          <Select
            labelId="sso-jit-default-role"
            label={t("sso.jitDefaultRole")}
            value={jitDefaultRole}
            displayEmpty
            notched
            onChange={(e) => setDraft({ ...draft, jitDefaultRole: e.target.value })}
          >
            <MenuItem value="">{t("sso.jitDefaultRoleUnset")}</MenuItem>
            {JIT_DEFAULT_ROLES.map((role) => (
              <MenuItem key={role} value={role}>{t(`roles.${role}`)}</MenuItem>
            ))}
          </Select>
          <FormHelperText>{t("sso.jitDefaultRoleHelp")}</FormHelperText>
        </FormControl>

        {backendsQ.isError ? <Alert severity="error">{t("sso.backendsFailed")}</Alert> : backendsQ.data && <>
        <Alert
          severity="info"
          // Bug-9308: honest-label variant — the status line already states
          // GCP IAM config is env-only (sso.gcpIamOn/Off); a help link
          // clarifying that env-only configuration is the only thing this
          // panel was missing (no audience/domain fields are added — that
          // would need a backend config API, out of this lane's scope).
          action={<HelpIconButton href="/help/admin/sso-configuration.html" />}
        >
          {backendsQ.data?.gcp_iam_enabled ? t("sso.gcpIamOn") : t("sso.gcpIamOff")}
        </Alert>
        <Alert severity="info">
          {backendsQ.data?.ldap_enabled ? t("sso.ldapOn") : t("sso.ldapOff")}
        </Alert>
        </>}

        <Button
          variant="contained"
          size="small"
          onClick={() => { if (!isWriteBlocked()) saveMut.mutate(false); }}
          disabled={
            isWriteBlocked() || (!oidcChanged && !samlChanged && !fieldsChanged && !jitDefaultChanged) || incompleteClient
          }
          sx={{ alignSelf: "flex-start" }}
        >
          {saveMut.isPending ? <CircularProgress size={16} /> : t("sso.save")}
        </Button>

        {saveMut.isSuccess && (
          <Alert severity="success">{t("sso.saved")}</Alert>
        )}
        {saveMut.isError && (
          <Alert severity="error">{extractApiError(saveMut.error, t("sso.saveFailed"))}</Alert>
        )}
      </Stack>

      <Stack spacing={1.5} sx={{ mt: 4 }}>
        <Typography variant="h6">{t("sso.signinLinkTitle")}</Typography>
        <Typography variant="body2" color="text.secondary">
          {t("sso.signinLinkHelp")}
        </Typography>
        <Typography variant="body2">
          {config.signin_link_set ? t("sso.signinLinkActive") : t("sso.signinLinkNone")}
        </Typography>
        {signinLink && (
          <TextField
            label={t("sso.signinLinkLabel")}
            value={signinLink}
            fullWidth
            size="small"
            InputProps={{ readOnly: true }}
          />
        )}
        <Stack direction="row" spacing={1}>
          <Button
            variant="outlined"
            size="small"
            disabled={isWriteBlocked()}
            onClick={() => changeLink(() => linkMut.mutate())}
          >
            {config.signin_link_set ? t("sso.signinLinkReplace") : t("sso.signinLinkCreate")}
          </Button>
          {config.signin_link_set && (
            <Button
              variant="outlined"
              size="small"
              color="error"
              disabled={isWriteBlocked()}
              onClick={() => changeLink(() => revokeLinkMut.mutate())}
            >
              {t("sso.signinLinkRevoke")}
            </Button>
          )}
        </Stack>
        {linkMut.isSuccess && <Alert severity="success">{t("sso.signinLinkCreated")}</Alert>}
        {linkMut.isError && (
          <Alert severity="error">{extractApiError(linkMut.error, t("sso.signinLinkFailed"))}</Alert>
        )}
        {revokeLinkMut.isError && (
          <Alert severity="error">{extractApiError(revokeLinkMut.error, t("sso.signinLinkFailed"))}</Alert>
        )}
      </Stack>
      <XmlaWindowsSignInPanel />
    </Box>
  );
}
