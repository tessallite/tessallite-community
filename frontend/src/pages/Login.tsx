import { useEffect, useState } from "react";
import { isAxiosError } from "axios";
import { destination, readSsoReturn, saveSsoReturn, type SignInReturn } from "../auth/signInReturn";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  Divider,
  Link,
  TextField,
  Typography,
} from "@mui/material";
import LockOpenIcon from "@mui/icons-material/LockOpen";
import PlayCircleOutlineIcon from "@mui/icons-material/PlayCircleOutline";
import { authApi, LegacyLogoutPendingError, LogoutUnconfirmedError, ssoApi, waitForLogout } from "../api/client";
import { publicHttpsUrl } from "../api/apiBase";
import { setSessionExpiry } from "../api/auth";
import { getCsrfToken } from "../api/csrf";
import { BRANDING_CHANGED_EVENT } from "../utils/brandingEvents";
import { useT } from "../i18n";

const DEMO_ENABLED = import.meta.env.VITE_ENABLE_DEMO_LOGIN === "true";
type DemoLogin = { tenant_id: string; email: string; password: string };

function parseDemoLogin(value: Partial<DemoLogin> | null): DemoLogin | null {
  if (typeof value?.tenant_id === "string" && value.tenant_id &&
      typeof value.email === "string" && value.email &&
      typeof value.password === "string" && value.password) {
    return { tenant_id: value.tenant_id, email: value.email, password: value.password };
  }
  return null;
}

// Bug-9558: about line (version / deployment type / build commit). All three
// come from the build environment via `define` in vite.config.ts. Missing
// values degrade gracefully: each portion (including the version) is omitted
// entirely rather than rendering a malformed placeholder like "vunknown" —
// see Bug-9558's DR-02 closeout for why a bare "unknown" version used to
// render as "Tessallite vunknown" (the template's own literal " v" prefix
// had no space before an already-substituted word).
const BUILD_VERSION = import.meta.env.VITE_TESSALLITE_VERSION;
const DEPLOYMENT_TYPE = import.meta.env.VITE_DEPLOYMENT_TYPE;
const BUILD_COMMIT_HASH = import.meta.env.VITE_BUILD_COMMIT_HASH;
const COMMUNITY_BUILD = DEPLOYMENT_TYPE === "Community Edition";
const BUILD_DEMO_LOGIN = DEMO_ENABLED && !COMMUNITY_BUILD ? parseDemoLogin({
  tenant_id: import.meta.env.VITE_DEMO_TENANT_SLUG,
  email: import.meta.env.VITE_DEMO_EMAIL,
  password: import.meta.env.VITE_DEMO_PASSWORD,
}) : null;

// Bug-9558 R2-07: a Docker image build-time label cannot express a runtime
// license fact — the same Community-release image is deployed with either a
// Community or an Enterprise licence, decided at INSTALL time and changeable
// afterward by uploading a new licence (see credentials-and-env.md's Licence
// Manager). `deploymentTypeOverride` carries the edition read from the
// deploy-time-generated `/edition.json` static artifact (see the fetch in the
// component below), taking precedence over the Docker build-arg default
// (VITE_DEPLOYMENT_TYPE) when present. VITE_DEPLOYMENT_TYPE alone remains
// correct for the two cases that ARE genuinely build/deploy-topology-fixed
// facts and never license-flip: "Dev Stack" and "Cloud Edition".
function aboutLine(
  t: (key: string, vars?: Record<string, string | number>) => string,
  deploymentTypeOverride?: string | null,
): string {
  const version = BUILD_VERSION?.trim();
  const deploymentType = (deploymentTypeOverride ?? DEPLOYMENT_TYPE)?.trim();
  // The about line shows the FIRST 13 characters of the commit hash
  // (the operator's example format [9138721837AH5] is 13 chars).
  const commitHash = BUILD_COMMIT_HASH?.trim().slice(0, 13);
  // The single login.about template carries the whole line; every portion is
  // folded into its placeholder value (leading space / "v" prefix / brackets
  // included) so an unset variable omits its portion cleanly instead of
  // leaving a stray literal character behind.
  return t("login.about", {
    deploymentType: deploymentType ? ` ${deploymentType}` : "",
    version: version ? ` v${version}` : "",
    commitHash: commitHash ? ` [${commitHash}]` : "",
  });
}

// Bug-9558 R2-07: format the /edition.json artifact's raw `edition` string
// (e.g. "community", "enterprise") into the same "<Name> Edition" form the
// build-time VITE_DEPLOYMENT_TYPE label already uses.
// Bug-9578 (R3-06, round-2 recheck): the previous version blindly title-cased
// whatever "edition" string /api/v1/edition returned, so an internal license
// state like "internal-unlimited" or "unactivated" rendered as an internal
// implementation detail ("Internal-unlimited Edition"). Known values are the
// finite domain the backend actually reports: shared/licensing/schema.py's
// KNOWN_EDITIONS (community, enterprise — the only values a real signed
// license carries) plus internal-unlimited (the dev/internal-unlimited
// manager, licensing_guard.py's _UnlimitedManager). Anything unrecognised
// gets no override — the build-time label stays in place rather than
// leaking a raw internal string to the login page.
const EDITION_LABELS: Record<string, string> = {
  community: "Community Edition",
  enterprise: "Enterprise Edition",
  "internal-unlimited": "Internal Edition",
};

function formatEditionLabel(edition: unknown): string | null {
  if (typeof edition !== "string") return null;
  return EDITION_LABELS[edition.trim().toLowerCase()] ?? null;
}

/** The server accepted the sign-in and the browser did not keep its cookies. */
class SessionNotKeptError extends Error {}

// The session cookies are sent for HTTPS only, so a browser drops them on a
// plain HTTP address of another computer and every page returns to sign-in.
function requireKeptSession() {
  if (!getCsrfToken()) throw new SessionNotKeptError();
}

export default function Login() {
  const t = useT();
  const navigate = useNavigate();
  const location = useLocation();
  const linkParams = new URLSearchParams(location.search);
  const linkedTenant = (linkParams.get("tenant") || "").trim();
  const [privateLink, setPrivateLink] = useState<{ tenant: string; key: string } | null>(null);
  const signedOutEverywhere =
    (location.state as { signedOutEverywhere?: boolean } | null)?.signedOutEverywhere === true;
  const ssoFailed = ["failed", "not-kept"].includes(linkParams.get("sso") ?? "");
  const [target] = useState<SignInReturn | null>(() => ssoFailed ? readSsoReturn() : location.state);
  const [isSystemLogin, setIsSystemLogin] = useState(!linkedTenant && target?.tenant === null);
  const [tenantId, setTenantId] = useState<string>(linkedTenant || target?.tenant || "");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [sessionNotKept, setSessionNotKept] = useState(linkParams.get("sso") === "not-kept");
  const [error, setError] = useState<string | null>(ssoFailed && !sessionNotKept ? t("login.ssoFailed") : null);
  const httpsUrl = sessionNotKept ? publicHttpsUrl() : null;
  const [logoutPending, setLogoutPending] = useState(false);
  const [ssoEnabled, setSsoEnabled] = useState<{
    saml: boolean;
    oidc: boolean;
  }>({ saml: false, oidc: false });
  // Bug-9558 R2-07: /edition.json is a plain static file (same-origin, no
  // auth) written by the deploy/install process — see
  // deploy/community/install.sh. It overrides the build-time
  // VITE_DEPLOYMENT_TYPE label for self-hosted installs where the same image
  // can carry either a Community or an Enterprise licence, decided at install
  // time and changeable afterward. Absent on Dev Stack / Cloud Edition builds
  // (nothing ever writes the file there), so this stays null and aboutLine()
  // falls back to the build-time label — never a broken or blank line.
  const [deploymentTypeOverride, setDeploymentTypeOverride] = useState<string | null>(null);
  const [demoLogin, setDemoLogin] = useState(BUILD_DEMO_LOGIN);

  useEffect(() => {
    let active = true;
    void waitForLogout().catch((failure: unknown) => {
      if (active && failure instanceof LegacyLogoutPendingError) setLogoutPending(true);
    });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!COMMUNITY_BUILD) return;
    const controller = new AbortController();
    fetch("/demo-login.json", { signal: controller.signal })
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!controller.signal.aborted) setDemoLogin(parseDemoLogin(data));
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const fragment = new URLSearchParams(location.hash.slice(1));
    if (!fragment.has("key")) return;
    const key = fragment.get("key")?.trim();
    setSsoEnabled({ saml: false, oidc: false });
    setPrivateLink(linkedTenant && key ? { tenant: linkedTenant, key } : null);
    navigate({ pathname: location.pathname, search: location.search }, { replace: true, state: location.state });
  }, [location, linkedTenant, navigate]);

  useEffect(() => {
    // Workspace-specific SSO is discoverable only from that workspace's
    // private sign-in link, never by typing a workspace name publicly.
    if (!linkedTenant || privateLink?.tenant !== linkedTenant) {
      setSsoEnabled({ saml: false, oidc: false });
      return;
    }
    let cancelled = false;
    ssoApi.getBackends(linkedTenant, privateLink.key).then((data) => {
      if (cancelled) return;
      const verified = Boolean(data.workspace_verified);
      setSsoEnabled({
        saml: verified && Boolean(data.saml_enabled),
        oidc: verified && Boolean(data.oidc_enabled),
      });
    }).catch(() => {
      if (!cancelled) console.warn("SSO backend check failed");
    });
    return () => { cancelled = true; };
  }, [linkedTenant, privateLink]);

  useEffect(() => {
    let cancelled = false;
    fetch("/edition.json")
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (cancelled || !data) return;
        setDeploymentTypeOverride(formatEditionLabel(data.edition));
      })
      .catch(() => {
        // Not present on this deployment (Dev Stack / Cloud Edition never
        // write it, and a fresh community install may not have run yet) —
        // stay on the build-time VITE_DEPLOYMENT_TYPE label.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function signInTenant(slug: string, emailAddr: string, pw: string) {
    const result = await authApi.login({ tenant_id: slug, email: emailAddr, password: pw });
    requireKeptSession();
    localStorage.setItem("tenant_id", slug);
    window.dispatchEvent(new Event(BRANDING_CHANGED_EVENT));
    if (result.expires_in) setSessionExpiry(result.expires_in);
    // Bug-837 fix: resolve role from /users/me (server authority) instead of
    // trusting the login response role directly into localStorage.
    try {
      const me = await authApi.me();
      if (me.role) {
        localStorage.setItem("user_role", me.role);
      } else {
        localStorage.removeItem("user_role");
      }
    } catch {
      // Fallback to login response if /me fails (should not happen)
      if (result.role) {
        localStorage.setItem("user_role", result.role);
      } else {
        localStorage.removeItem("user_role");
      }
    }
    saveSsoReturn(null);
    navigate(destination(target, slug), { replace: true });
  }

  function clearMessages() {
    setError(null);
    setSessionNotKept(false);
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    clearMessages();
    try {
      if (isSystemLogin) {
        const result = await authApi.systemLogin({ email, password });
        requireKeptSession();
        // System login JWT carries role=system_admin; the /users/me endpoint
        // requires a tenant context so we set the role from the JWT claim
        // directly (system_admin is always system_admin).
        localStorage.setItem("user_role", "system_admin");
        localStorage.removeItem("tenant_id");
        if (result.expires_in) setSessionExpiry(result.expires_in);
        saveSsoReturn(null);
        navigate(destination(target, null), { replace: true });
      } else {
        await signInTenant(tenantId, email, password);
      }
    } catch (error) {
      const credentialError = isSystemLogin ? "login.systemLoginFailed" : "login.tenantLoginFailed";
      showSignInError(error, credentialError);
    } finally {
      setLoading(false);
    }
  }

  async function handleDemoLogin() {
    if (!demoLogin) return;
    setLoading(true);
    clearMessages();
    try {
      await signInTenant(demoLogin.tenant_id, demoLogin.email, demoLogin.password);
    } catch (error) {
      showSignInError(error, "login.demoLoginFailed", { slug: demoLogin.tenant_id });
    } finally {
      setLoading(false);
    }
  }

  async function handleSsoLogin(url: string) {
    setLoading(true);
    clearMessages();
    try {
      await waitForLogout();
      saveSsoReturn(target);
      window.location.assign(url);
    } catch (error) {
      showSignInError(error, "login.logoutUnconfirmed");
      setLoading(false);
    }
  }

  function showSignInError(failure: unknown, key: string, vars?: Record<string, string>) {
    const pending = failure instanceof LegacyLogoutPendingError;
    setLogoutPending(pending);
    if (pending) return;
    if (failure instanceof SessionNotKeptError) {
      setSessionNotKept(true);
      return;
    }
    if (failure instanceof LogoutUnconfirmedError) key = "login.logoutUnconfirmed";
    else if (isAxiosError(failure)) {
      const response = failure.response;
      if (response?.status === 429) {
        key = response.data?.limit ? "login.tooMany" : "login.locked";
      } else if (response?.status === 403 || response?.status === 413) key = "login.refused";
      else if (!response || response.status === 409 || response.status >= 500) key = "login.unavailable";
    }
    setError(t(key, vars));
  }

  return (
    <Box
      sx={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: "background.default",
      }}
    >
      <Card sx={{ width: 380 }}>
        <CardContent sx={{ p: 4 }}>
          <Box display="flex" alignItems="center" gap={1} mb={1}>
            <img src="/favicon.png" alt={t("login.logoAlt")} width={32} height={32} />
            <Typography variant="h5" fontWeight={700}>
              {t("login.appName")}
            </Typography>
          </Box>
          <Typography variant="body2" color="text.secondary" mb={3}>
            {isSystemLogin ? t("login.systemAdminSubtitle") : t("login.tenantSubtitle")}
          </Typography>

          {signedOutEverywhere && <Alert severity="success" sx={{ mb: 2 }}>{t("login.signedOutEverywhere")}</Alert>}
          {logoutPending && <Alert severity="info" sx={{ mt: 2 }}>{t("login.legacyLogoutPending")}</Alert>}
          {error && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {error}
            </Alert>
          )}

          {sessionNotKept && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {t("login.sessionNotKept")}
              {httpsUrl && <Link href={httpsUrl} sx={{ display: "block", mt: 1 }}>{httpsUrl}</Link>}
            </Alert>
          )}

          <Box component="form" onSubmit={handleSubmit}>
            {!isSystemLogin && (
              <TextField
                label={t("login.workspaceLabel")}
                fullWidth
                margin="normal"
                value={tenantId}
                onChange={(e) => setTenantId(e.target.value)}
                required
                autoFocus
              />
            )}
            <TextField
              label={t("login.emailLabel")}
              type="email"
              fullWidth
              margin="normal"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              autoFocus={isSystemLogin}
            />
            <TextField
              label={t("login.passwordLabel")}
              type="password"
              fullWidth
              margin="normal"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
            />
            <Button
              type="submit"
              variant="contained"
              fullWidth
              size="large"
              disabled={loading}
              sx={{ mt: 2 }}
            >
              {loading ? <CircularProgress size={22} /> : t("login.signInButton")}
            </Button>
          </Box>

          {!isSystemLogin && linkedTenant && privateLink?.tenant === linkedTenant && tenantId.trim() === linkedTenant
            && (ssoEnabled.saml || ssoEnabled.oidc) && (
            <>
              <Divider sx={{ my: 2 }}>{t("login.orDivider")}</Divider>
              {ssoEnabled.saml && (
                <Button
                  variant="outlined"
                  fullWidth
                  size="large"
                  startIcon={<LockOpenIcon />}
                  disabled={loading}
                  sx={{ mb: 1 }}
                  onClick={() => handleSsoLogin(ssoApi.samlLoginUrl(linkedTenant))}
                >
                  {t("login.signInWithSaml")}
                </Button>
              )}
              {ssoEnabled.oidc && (
                <Button
                  variant="outlined"
                  fullWidth
                  size="large"
                  startIcon={<LockOpenIcon />}
                  disabled={loading}
                  onClick={() => handleSsoLogin(ssoApi.oidcLoginUrl(linkedTenant))}
                >
                  {t("login.signInWithOidc")}
                </Button>
              )}
            </>
          )}

          {!isSystemLogin && demoLogin && (
            <>
              <Divider sx={{ my: 2 }}>{t("login.orDivider")}</Divider>
              <Button
                variant="outlined"
                fullWidth
                size="large"
                startIcon={<PlayCircleOutlineIcon />}
                disabled={loading}
                onClick={handleDemoLogin}
              >
                {t("login.signInToDemo", { slug: demoLogin.tenant_id })}
              </Button>
            </>
          )}

          <Box mt={2} textAlign="center">
            <Link
              component="button"
              variant="body2"
              onClick={() => {
                setIsSystemLogin(!isSystemLogin);
                clearMessages();
              }}
            >
              {isSystemLogin
                ? t("login.backToTenantLogin")
                : t("login.systemAdminLogin")}
            </Link>
          </Box>

          <Box mt={3} textAlign="center">
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="login-about"
            >
              {aboutLine(t, deploymentTypeOverride)}
            </Typography>
          </Box>
        </CardContent>
      </Card>
    </Box>
  );
}
