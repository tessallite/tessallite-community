import { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Paper,
  Typography,
} from "@mui/material";
import { safeLocalGet } from "../utils/safeLocalStorage";
import { useT } from "../i18n";
import { clearSession, SESSION_AUTHENTICATED_EVENT } from "../api/auth";

export default function SessionExpiredOverlay() {
  const t = useT();
  const [visible, setVisible] = useState(false);
  const navigate = useNavigate();
  const { pathname, search, hash } = useLocation();
  const publicAuthPage = pathname === "/login" || pathname.startsWith("/sso/");

  useEffect(() => {
    function handler() {
      if (!publicAuthPage) setVisible(true);
    }
    const authenticated = () => setVisible(false);
    if (publicAuthPage) setVisible(false);
    window.addEventListener("tessallite:session-expired", handler);
    window.addEventListener(SESSION_AUTHENTICATED_EVENT, authenticated);
    return () => {
      window.removeEventListener("tessallite:session-expired", handler);
      window.removeEventListener(SESSION_AUTHENTICATED_EVENT, authenticated);
    };
  }, [publicAuthPage]);

  const handleSignIn = useCallback(() => {
    const tenant = safeLocalGet("user_role", "") === "system_admin" ? null : safeLocalGet("tenant_id", "");
    const state = { path: pathname + search + hash, tenant };
    clearSession();
    setVisible(false);
    navigate("/login", { replace: true, state });
  }, [navigate, pathname, search, hash]);

  if (!visible || publicAuthPage) return null;

  return (
    <Box
      sx={{
        position: "fixed",
        top: 0,
        left: 0,
        right: 0,
        zIndex: (t) => t.zIndex.modal + 100,
        pointerEvents: "none",
        display: "flex",
        justifyContent: "center",
        pt: 2,
      }}
    >
      <Paper
        elevation={8}
        sx={{
          p: 3,
          maxWidth: 420,
          textAlign: "center",
          pointerEvents: "auto",
        }}
      >
        <Typography variant="h6" gutterBottom>
          {t("session.expired")}
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {t("session.expiredBody")}
        </Typography>
        <Button variant="contained" size="large" onClick={handleSignIn}>
          {t("session.signIn")}
        </Button>
      </Paper>
    </Box>
  );
}
