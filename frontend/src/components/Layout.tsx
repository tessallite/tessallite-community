import { safeLocalGet } from "../utils/safeLocalStorage";
import { Link, Outlet, useNavigate, useParams, useLocation } from "react-router-dom";
import { useT } from "../i18n";
import { useLanguagePreference } from "../hooks/useLanguagePreference";
import {
  AppBar,
  Box,
  ButtonBase,
  Drawer,
  IconButton,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Toolbar,
  Tooltip,
  Typography,
} from "@mui/material";
import AdminPanelSettingsIcon from "@mui/icons-material/AdminPanelSettings";
import SettingsIcon from "@mui/icons-material/Settings";
import WorkspacePremiumIcon from "@mui/icons-material/WorkspacePremium";
import LocaleSelector from "./LocaleSelector";
import SearchOutlinedIcon from "@mui/icons-material/SearchOutlined";
import EditionBadge from "./EditionBadge";
import AccountMenuButton from "./AccountMenuButton";
import { useTenantBranding } from "../hooks/useTenantBranding";
import { useModelBuilderChrome } from "../store/modelBuilderChrome";

const DRAWER_WIDTH = 220;

// Top AppBar is 64px on desktop; keep content a generous gap below it.
// UI guideline: never let page content touch the top stripe.
const APP_BAR_OFFSET = 9; // theme.spacing(9) = 72px (64 AppBar + 8 breathing room)

export default function Layout() {
  const navigate = useNavigate();
  const location = useLocation();
  const t = useT();
  useLanguagePreference();
  const params = useParams<{
    tenantId?: string;
    projectId?: string;
    modelId?: string;
  }>();

  const userRole = safeLocalGet("user_role", "");
  const isSystemAdmin = userRole === "system_admin";
  const canOpenConfig = isSystemAdmin;

  const branding = useTenantBranding().data;

  const isBuilderRoute = !!params.modelId;
  const isExplorerRoute = location.pathname === "/";
  const hideLayoutDrawer = isBuilderRoute || isExplorerRoute || !isSystemAdmin;
  // Redesign D12: the Model Builder's compact header replaces the app bar;
  // the More menu there carries the app bar items. Expanded, the app bar
  // returns with the model search field.
  const builderHeaderExpanded = useModelBuilderChrome((s) => s.headerExpanded);
  const setBuilderSearchOpen = useModelBuilderChrome((s) => s.setSearchOpen);
  const hideAppBar = isBuilderRoute && !builderHeaderExpanded;
  const noTopOffset = isExplorerRoute || hideAppBar;

  function handleOpenConfig() {
    if (isSystemAdmin) navigate("/system/configuration");
  }

  const onConfigRoute = location.pathname === "/system/configuration";
  const onLicenseRoute = location.pathname === "/system/license";

  return (
    <Box sx={{ display: "flex" }}>
      {!hideAppBar && (
      <AppBar
        position="fixed"
        elevation={2}
        sx={{ zIndex: (t) => t.zIndex.drawer + 1, bgcolor: "primary.main" }}
      >
        <Toolbar>
          <Box component={Link} to="/" display="flex" alignItems="center" gap={1.5}
            sx={{ flexGrow: isBuilderRoute ? 0 : 1, color: "inherit", textDecoration: "none" }}>
            <img src={branding?.logo_url || "/favicon.png"} alt={t("nav.logoAlt")} width={28} height={28} />
            <Typography
              variant="h6"
              noWrap
              sx={{ fontWeight: 700 }}
            >
              {branding?.app_title || t("branding.appTitleFallback")}
            </Typography>
          </Box>
          {isBuilderRoute && (
            <ButtonBase
              onClick={() => setBuilderSearchOpen(true)}
              aria-label={t("modelSearch.open")}
              data-testid="appbar-model-search"
              sx={{
                mx: 3,
                width: 460,
                maxWidth: "40vw",
                height: 36,
                px: 1.5,
                gap: 1,
                justifyContent: "flex-start",
                borderRadius: 1,
                bgcolor: "rgba(255,255,255,0.12)",
                border: "1px solid rgba(255,255,255,0.35)",
                color: "common.white",
                "&:hover": { bgcolor: "rgba(255,255,255,0.18)" },
                "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "common.white" },
              }}
            >
              <SearchOutlinedIcon fontSize="small" />
              <Typography variant="body2" noWrap sx={{ flexGrow: 1, textAlign: "start", opacity: 0.9 }}>
                {t("modelSearch.fieldPlaceholder")}
              </Typography>
              <Box
                component="span"
                sx={{ fontSize: 11, px: 0.75, py: 0.125, borderRadius: 0.5, border: "1px solid rgba(255,255,255,0.5)" }}
              >
                {t("modelSearch.keyHint")}
              </Box>
            </ButtonBase>
          )}
          {isBuilderRoute && <Box sx={{ flexGrow: 1 }} />}
          {isSystemAdmin && (
            <Typography variant="body2" sx={{ opacity: 0.7, mr: 2 }}>
              {t("nav.systemAdmin")}
            </Typography>
          )}

          {isSystemAdmin && (
            <Tooltip title={t("nav.licenseEdition")}>
              <IconButton
                size="large"
                aria-label={t("nav.aria.openLicense")}
                onClick={() => navigate("/system/license")}
                color="inherit"
                sx={{ opacity: onLicenseRoute ? 1 : 0.85, mr: 0.5 }}
              >
                <WorkspacePremiumIcon />
              </IconButton>
            </Tooltip>
          )}

          {canOpenConfig && (
            <Tooltip title={t("nav.configuration")}>
              <IconButton
                size="large"
                aria-label={t("nav.aria.openConfiguration")}
                onClick={handleOpenConfig}
                color="inherit"
                sx={{ opacity: onConfigRoute ? 1 : 0.85, mr: 0.5 }}
              >
                <SettingsIcon />
              </IconButton>
            </Tooltip>
          )}

          <EditionBadge />

          <LocaleSelector />

          <AccountMenuButton />
        </Toolbar>
      </AppBar>
      )}

      {!hideLayoutDrawer && (
        <Drawer
          variant="permanent"
          sx={{
            width: DRAWER_WIDTH,
            flexShrink: 0,
            "& .MuiDrawer-paper": {
              width: DRAWER_WIDTH,
              boxSizing: "border-box",
            },
          }}
        >
          <Toolbar />
          <Box sx={{ overflow: "auto" }}>
            <List dense>
              {isSystemAdmin && (
                <ListItemButton
                  onClick={() => navigate("/")}
                  sx={{ borderRadius: 1, mx: 0.5 }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <AdminPanelSettingsIcon />
                  </ListItemIcon>
                  <ListItemText primary={t("nav.tenants")} />
                </ListItemButton>
              )}
              {isSystemAdmin && (
                <ListItemButton
                  selected={onLicenseRoute}
                  onClick={() => navigate("/system/license")}
                  sx={{ borderRadius: 1, mx: 0.5 }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <WorkspacePremiumIcon />
                  </ListItemIcon>
                  <ListItemText primary={t("nav.licenseEdition")} />
                </ListItemButton>
              )}
            </List>
          </Box>
        </Drawer>
      )}

      <Box
        component="main"
        sx={{
          flexGrow: 1,
          p: 0,
          mt: noTopOffset ? 0 : APP_BAR_OFFSET,
          // When the AppBar is shown (non-explorer routes), reserve the
          // offset + breathing room so page content never tucks under the
          // top stripe. Inner pages control their own padding.
          height: noTopOffset
            ? "100vh"
            : `calc(100vh - ${APP_BAR_OFFSET * 8}px)`,
          display: "flex",
          flexDirection: "column",
          minWidth: 0,
          overflow: "hidden",
        }}
      >
        <Outlet />
      </Box>
    </Box>
  );
}
