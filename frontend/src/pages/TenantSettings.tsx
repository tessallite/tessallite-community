import { useState } from "react";
import { Navigate } from "react-router-dom";
import { Box, Tab, Tabs, Typography } from "@mui/material";
import { currentUserRole } from "../auth/currentUser";
import { useT } from "../i18n";
import UsersAccessPanel from "../components/Admin/UsersAccessPanel";
import SsoSettingsPanel from "../components/Admin/SsoSettingsPanel";
import EmbedTokensPanel from "../components/Admin/EmbedTokensPanel";
import AlertsPanel from "../components/Panels/AlertsPanel";
import BrandingPanel from "../components/Settings/BrandingPanel";

export default function TenantSettings() {
  const t = useT();
  const [tab, setTab] = useState("users");
  if (currentUserRole() !== "tenant_admin") return <Navigate to="/" replace />;

  return (
    <Box sx={{ p: 3, overflow: "auto", flex: 1 }}>
      <Typography variant="h5">{t("admin.tenantSettings")}</Typography>
      <Tabs value={tab} onChange={(_, value) => setTab(value)} variant="scrollable">
        <Tab value="users" label={t("admin.users")} />
        <Tab value="sso" label={t("projectNav.ssoIdp")} />
        <Tab value="alerts" label={t("admin.tenantAlerts")} />
        <Tab value="branding" label={t("projectNav.branding")} />
        <Tab value="tokens" label={t("projectNav.embedTokens")} />
      </Tabs>
      {tab === "users" && <UsersAccessPanel />}
      {tab === "sso" && <SsoSettingsPanel />}
      {tab === "alerts" && <Box sx={{ mt: 2 }}><AlertsPanel scope="tenant" /></Box>}
      {tab === "branding" && <BrandingPanel />}
      {tab === "tokens" && <EmbedTokensPanel />}
    </Box>
  );
}
