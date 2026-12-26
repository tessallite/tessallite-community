import { destination, readSsoReturn, saveSsoReturn } from "../auth/signInReturn";
import { useEffect } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box, CircularProgress, Typography } from "@mui/material";
import { useT } from "../i18n";
import { authApi } from "../api/client";
import { getCsrfToken } from "../api/csrf";
import { BRANDING_CHANGED_EVENT } from "../utils/brandingEvents";

export default function SsoCallback() {
  const t = useT();
  const [params] = useSearchParams();
  const navigate = useNavigate();

  useEffect(() => {
    let active = true;
    const tenant = params.get("tenant_id");
    if (tenant) {
      localStorage.setItem("tenant_id", tenant);
      // Bug-5982: the SSO path bypasses Login.tsx, so it must independently
      // tell the theme owner (main.tsx Root) to re-read tenant_id and
      // refetch branding for the newly-known tenant in this same tab.
      window.dispatchEvent(new Event(BRANDING_CHANGED_EVENT));
    }

    // Bug-836/837 fix: resolve role from server via /users/me instead of
    // trusting URL parameters. The JWT cookie was already set by the SSO
    // redirect, so /users/me will authenticate using it.
    authApi
      .me()
      .then((user) => {
        if (!active) return;
        if (user.role) {
          localStorage.setItem("user_role", user.role);
        } else {
          localStorage.removeItem("user_role");
        }
        const target = readSsoReturn();
        saveSsoReturn(null);
        navigate(destination(target, tenant), { replace: true });
      })
      .catch(() => {
        if (!active) return;
        localStorage.removeItem("user_role");
        navigate(`/login?sso=${getCsrfToken() ? "failed" : "not-kept"}`, { replace: true });
      });
    return () => { active = false; };
  }, [params, navigate]);

  return (
    <Box
      sx={{
        minHeight: "100vh",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <CircularProgress size={32} />
      <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
        {t("ssoCallback.completingSignIn")}
      </Typography>
    </Box>
  );
}
