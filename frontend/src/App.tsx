import { lazy, Suspense, useEffect, useState } from "react";
import { safeLocalGet, safeLocalSet } from "./utils/safeLocalStorage";
import {
  createBrowserRouter,
  Navigate,
  Outlet,
  RouterProvider,
  useRouteError,
  useSearchParams,
} from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Alert, Box, Button, CircularProgress, Snackbar, Stack, Toolbar } from "@mui/material";
import Layout from "./components/Layout";
import RequireAuth from "./components/RequireAuth";
import { ConfirmProvider } from "./components/Confirm";
import ChunkErrorBoundary, { ScreenError } from "./components/ChunkErrorBoundary";
import SessionExpiredOverlay from "./components/SessionExpiredOverlay";
import { authApi } from "./api/client";
import { useBuilderStore, type GlobalMessage } from "./store/builderStore";
import { useT, I18nContext, getMessages, loadLocale, RTL_LOCALES } from "./i18n";
import { setDateLanguage } from "./i18n/dates";
import Login from "./pages/Login";

// Route-level code splitting. Login stays eager because it's the landing
// page every new session hits; everything else loads on demand.
const Explorer = lazy(() => import("./pages/Explorer"));
const ModelBuilder = lazy(() => import("./pages/ModelBuilder"));
const PublicGlossary = lazy(() => import("./pages/PublicGlossary"));
const TenantSettings = lazy(() => import("./pages/TenantSettings"));
const SystemAdmin = lazy(() => import("./pages/SystemAdmin"));
const SystemConfiguration = lazy(
  () => import("./pages/SystemConfiguration"),
);
const LicenseEdition = lazy(() => import("./pages/LicenseEdition"));
const AgentChat = lazy(() => import("./pages/AgentChat"));
const AgentLog = lazy(() => import("./pages/AgentLog"));
const AuditLog = lazy(() => import("./pages/AuditLog"));
const WelcomeWizard = lazy(
  () => import("./components/WelcomeWizard/WelcomeWizard"),
);
const GroupMappings = lazy(() => import("./pages/GroupMappings"));
const SsoCallback = lazy(() => import("./pages/SsoCallback"));
const WebhooksPage = lazy(() => import("./pages/Webhooks"));
const AccessTokens = lazy(() => import("./pages/AccessTokens"));

function RouteFallback() {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        minHeight: "40vh",
      }}
    >
      <CircularProgress size={28} />
    </Box>
  );
}

function PageNotFound() {
  const t = useT();
  return (
    <Box component="main" p={4}>
      <h1>{t("explorer.pageNotFound")}</h1>
      <Button href="/">{t("explorer.workspace")}</Button>
    </Box>
  );
}

function IndexRedirect() {
  const role = safeLocalGet("user_role", "");
  const [params] = useSearchParams();
  const tour = params.get("tour");

  const me = useQuery({
    queryKey: ["me"],
    queryFn: () => authApi.me(),
    staleTime: 60_000,
    retry: false,
    enabled: role !== "system_admin",
  });

  const currentRole = role === "system_admin" ? role : me.data?.role;
  useEffect(() => {
    if (currentRole && currentRole !== role) safeLocalSet("user_role", currentRole);
  }, [currentRole, role]);

  if (currentRole === "system_admin") return <Navigate to="/system" replace />;
  if (me.isLoading) return <RouteFallback />;
  // A new account gets a fresh page: its selection and pins are its own.
  const explorer = { userId: me.data?.id, initialProjectId: params.get("project") };
  if (tour === "sources" || tour === "measures" || tour === "measure-query" || tour === "endpoints") {
    return <Explorer key={me.data?.id} {...explorer} tourPanel={tour} />;
  }

  // The welcome wizard walks through setup actions — add sources, build a
  // model, run a query, connect BI — which only an admin or modeler can do.
  // It was previously shown to every role EXCEPT tenant_admin, i.e. exactly
  // backwards: viewers (who can do none of the steps) saw it and the tenant
  // admin (the person the walkthrough is for) never did. Show it only to the
  // setup-capable roles (F-029-19).
  const SETUP_ROLES = ["tenant_admin", "modeler"];
  if (
    me.data &&
    !me.data.has_completed_onboarding &&
    SETUP_ROLES.includes(me.data.role)
  ) {
    return <Navigate to="/welcome" replace />;
  }

  return <Explorer key={me.data?.id} {...explorer} />;
}

function RouteError() {
  return <ScreenError error={useRouteError()} />;
}

// The shell gives Explorer no top offset because Explorer clears the fixed app
// bar itself; when Explorer fails, its replacement has to clear the bar too.
function ExplorerRouteError() {
  return (
    <>
      <Toolbar />
      <RouteError />
    </>
  );
}

function Toast({ message, onClose }: { message: GlobalMessage; onClose: () => void }) {
  const isError = message.severity === "error";
  return (
    <Snackbar
      open
      autoHideDuration={isError ? null : 6000}
      onClose={(_, reason) => {
        if (reason !== "clickaway" || !isError) onClose();
      }}
      // The surrounding stack places the toasts, so two never overlap.
      sx={{ position: "static", transform: "none", pointerEvents: "auto" }}
    >
      <Alert severity={message.severity} onClose={onClose} variant="filled" sx={{ width: "100%" }}>
        {message.text}
      </Alert>
    </Snackbar>
  );
}

function RootShell() {
  const displayLocale = useBuilderStore((s) => s.displayLocale);
  // Bug-9559: ONE app-wide toast for every transient/success/outcome
  // notification, mounted above the whole route tree so it works from any
  // page — not just the Model Builder, which previously had the only
  // renderer for this same store slice. Field-adjacent form-validation
  // errors correctly stay as panel-local inline <Alert>s (a different
  // message class); this covers only setGlobalMessage callers.
  const globalMessage = useBuilderStore((s) => s.globalMessage);
  const clearGlobalMessage = useBuilderStore((s) => s.clearGlobalMessage);
  const globalNotice = useBuilderStore((s) => s.globalNotice);
  const clearGlobalNotice = useBuilderStore((s) => s.clearGlobalNotice);
  // Bug-7726: locale bundles are lazy-loaded. Trigger the async load when
  // the display locale changes, then re-render once the bundle is cached.
  const [, setLocaleVersion] = useState(0);
  useEffect(() => {
    if (displayLocale) {
      loadLocale(displayLocale).then(() => setLocaleVersion((v) => v + 1));
    }
  }, [displayLocale]);
  const messages = getMessages(displayLocale);
  // Set before the pages below render, so their dates change with their texts.
  const dateLanguage = displayLocale ? displayLocale.split("-")[0] : null;
  setDateLanguage(dateLanguage, dateLanguage !== null && RTL_LOCALES.has(dateLanguage));

  // Bug-6509: keep <html lang> and dir in sync with the active UI locale.
  useEffect(() => {
    const lang = displayLocale ? displayLocale.split("-")[0] : "en";
    document.documentElement.lang = lang;
    document.documentElement.dir = RTL_LOCALES.has(lang) ? "rtl" : "ltr";
  }, [displayLocale]);

  return (
    <I18nContext.Provider value={messages}>
      <ConfirmProvider>
        <SessionExpiredOverlay />
        <Suspense fallback={<RouteFallback />}>
          <Outlet />
        </Suspense>
        <Stack
          spacing={1}
          sx={{
            position: "fixed", bottom: { xs: 8, sm: 24 }, left: 8, right: 8,
            alignItems: "center", pointerEvents: "none", zIndex: "snackbar",
          }}
        >
          {globalNotice && <Toast key={globalNotice.id} message={globalNotice} onClose={clearGlobalNotice} />}
          {globalMessage && <Toast key={globalMessage.id} message={globalMessage} onClose={clearGlobalMessage} />}
        </Stack>
      </ConfirmProvider>
    </I18nContext.Provider>
  );
}

// Data router — required so `useBlocker` (the unsaved-edits navigation
// guard in the Model Builder) has a router context to attach to.
const router = createBrowserRouter([
  {
    element: <RootShell />,
    errorElement: <RouteError />,
    children: [
      { errorElement: <RouteError />, children: [
        { path: "/login", element: <Login /> },
        { path: "/sso/callback", element: <SsoCallback /> },
        { path: "/g/:token", element: <PublicGlossary /> },
        {
          path: "/",
          element: (
            <RequireAuth>
              <Layout />
            </RequireAuth>
          ),
          children: [{ errorElement: <RouteError />, children: [
              { index: true, element: <IndexRedirect />, errorElement: <ExplorerRouteError /> },
              { path: "welcome", element: <WelcomeWizard /> },
              { path: "account/tokens", element: <AccessTokens /> },
              { path: "system", element: <SystemAdmin /> },
              { path: "system/configuration", element: <SystemConfiguration /> },
              { path: "system/license", element: <LicenseEdition /> },
              { path: "admin", element: <Navigate to="/" replace /> },
              { path: "admin/settings", element: <TenantSettings /> },
              { path: "admin/audit-log", element: <AuditLog /> },
              { path: "admin/group-mappings", element: <GroupMappings /> },
              { path: "admin/webhooks", element: <WebhooksPage /> },
              {
                path: "tenants/:tenantId/projects/:projectId/models/:modelId",
                element: <ModelBuilder />,
              },
              {
                path: "tenants/:tenantId/projects/:projectId/agent",
                element: <AgentChat />,
              },
              {
                path: "tenants/:tenantId/projects/:projectId/agent-log",
                element: <AgentLog />,
              },
          ] }],
        },
        { path: "*", element: <PageNotFound /> },
      ] },
    ],
  },
]);

export default function App() {
  return (
    <ChunkErrorBoundary>
      <RouterProvider router={router} />
    </ChunkErrorBoundary>
  );
}
