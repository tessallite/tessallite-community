import { useSessionGuard } from "../../../api/auth";
import { useConfirm } from "../../Confirm";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Divider,
  FormControlLabel,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Switch,
  Tooltip,
  Typography,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import SearchOutlinedIcon from "@mui/icons-material/SearchOutlined";
import HistoryOutlinedIcon from "@mui/icons-material/HistoryOutlined";
import ImportExportOutlinedIcon from "@mui/icons-material/ImportExportOutlined";
import SettingsOutlinedIcon from "@mui/icons-material/SettingsOutlined";
import WorkspacePremiumIcon from "@mui/icons-material/WorkspacePremium";
import MoreHorizOutlinedIcon from "@mui/icons-material/MoreHorizOutlined";
import UnfoldMoreIcon from "@mui/icons-material/UnfoldMore";
import UnfoldLessIcon from "@mui/icons-material/UnfoldLess";
import HelpIconButton from "../../HelpIconButton";
import NotificationBell from "../NotificationBell";
import ModelAlertsBadge from "../ModelAlertsBadge";
import MiniTabs from "../MiniTabs";
import EditionBadge from "../../EditionBadge";
import LocaleSelector from "../../LocaleSelector";
import AccountMenuButton from "../../AccountMenuButton";
import { useT } from "../../../i18n";
import { useTenantBranding } from "../../../hooks/useTenantBranding";
import { useModelBuilderChrome } from "../../../store/modelBuilderChrome";
import { safeLocalGet } from "../../../utils/safeLocalStorage";
import { ModelToolbarActions, type ToolbarDialogActions } from "./ModelToolbarActions";
import ViewAsPicker from "./ViewAsPicker";

const HELP_HREF = "/help/modelling/model-canvas-tour.html";

interface Props {
  projectId: string;
  modelId: string;
  projectSlug: string;
  projectName: string;
  modelName: string;
  isDeployed: boolean;
  lastDeployedAt?: string | null;
  readOnly: boolean;
  modelEnabled: boolean;
  enabledTogglePending: boolean;
  onToggleEnabled: (enabled: boolean) => void;
  onOpenSettings: () => void;
}

/**
 * Model Builder header. Compact by default (48 px minimum, wrapping when
 * needed; app-bar items sit in More). Expanded, the app bar returns
 * with the search field, and the header shows the model row and the tab row
 * (redesign spec 10, D12). Every control keeps its behaviour in both forms.
 */
export default function ModelBuilderHeader(props: Props) {
  const expanded = useModelBuilderChrome((s) => s.headerExpanded);
  const confirm = useConfirm();
  const isCurrentSession = useSessionGuard();
  const t = useT();
  const Header = expanded ? FullHeader : CompactHeader;
  async function toggle(enabled: boolean) {
    if (!enabled && props.isDeployed && !await confirm({
      mode: "simple",
      title: t("explorer.disableTitle"),
      message: t("explorer.disableMessage", { name: props.modelName }),
      confirmLabel: t("explorer.disableTitle"),
    })) return;
    if (isCurrentSession()) props.onToggleEnabled(enabled);
  }
  return <Header {...props} onToggleEnabled={toggle} />;
}

function iconButtonSx() {
  return { color: "text.secondary" } as const;
}

function SearchButton() {
  const t = useT();
  const setSearchOpen = useModelBuilderChrome((s) => s.setSearchOpen);
  return (
    <Tooltip title={t("modelSearch.buttonTooltip")}>
      <IconButton size="small" onClick={() => setSearchOpen(true)} aria-label={t("modelSearch.open")} data-testid="btn-model-search" sx={iconButtonSx()}>
        <SearchOutlinedIcon fontSize="small" />
      </IconButton>
    </Tooltip>
  );
}

function HeaderToggle() {
  const t = useT();
  const expanded = useModelBuilderChrome((s) => s.headerExpanded);
  const toggle = useModelBuilderChrome((s) => s.toggleHeader);
  const label = expanded ? t("modelHeader.collapse") : t("modelHeader.expand");
  return (
    <Tooltip title={label}>
      <IconButton size="small" onClick={toggle} aria-label={label} aria-expanded={expanded ? "true" : "false"} data-testid="btn-header-toggle" sx={iconButtonSx()}>
        {expanded ? <UnfoldLessIcon fontSize="small" /> : <UnfoldMoreIcon fontSize="small" />}
      </IconButton>
    </Tooltip>
  );
}

function ModelTitle({ projectName, modelName, variant }: { projectName: string; modelName: string; variant: "compact" | "full" }) {
  const t = useT();
  const size = variant === "full" ? "h6" : "subtitle1";
  return (
    <Typography variant={size} fontWeight={700} noWrap sx={{ minWidth: 80, flexShrink: 1 }}>
      {projectName}
      <Typography component="span" variant={size} fontWeight={400} color="text.secondary" sx={{ mx: 0.75 }}>
        {t("modelBuilder.projectModelSeparator")}
      </Typography>
      {modelName}
    </Typography>
  );
}

function BackButton({ projectId }: { projectId: string }) {
  const t = useT();
  const navigate = useNavigate();
  return (
    <Tooltip title={t("builder.backToProject")}>
      <IconButton size="small" onClick={() => navigate(`/?project=${encodeURIComponent(projectId)}`)} aria-label={t("builder.backToProject")}>
        <ArrowBackIcon fontSize="small" />
      </IconButton>
    </Tooltip>
  );
}

function EnabledSwitch({ modelEnabled, onToggleEnabled, disabled }: { modelEnabled: boolean; onToggleEnabled: (v: boolean) => void; disabled: boolean }) {
  const t = useT();
  return (
    <FormControlLabel
      sx={{ ml: 1, mr: 0, flexShrink: 0 }}
      control={
        <Switch
          size="small"
          checked={modelEnabled}
          onChange={(e) => onToggleEnabled(e.target.checked)}
          disabled={disabled}
        />
      }
      label={
        <Typography variant="caption" color="text.secondary">
          {t("modelBuilder.modelEnabled")}
        </Typography>
      }
    />
  );
}

function CompactHeader(props: Props) {
  const t = useT();
  const branding = useTenantBranding().data;
  const navigate = useNavigate();
  const isSystemAdmin = safeLocalGet("user_role", "") === "system_admin";
  const [moreAnchor, setMoreAnchor] = useState<HTMLElement | null>(null);
  const closeMore = () => setMoreAnchor(null);

  return (
    <Box
      data-testid="model-builder-header"
      data-variant="compact"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1.5,
        flexWrap: "wrap",
        flexShrink: 0,
        minHeight: 48,
        py: 0.5,
        px: 1.5,
        borderTop: 4,
        borderTopColor: "primary.main",
        borderBottom: 1,
        borderBottomColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Box
        component="img"
        src={branding?.logo_url || "/favicon.png"}
        alt={t("nav.logoAlt")}
        sx={{ width: 24, height: 24, flexShrink: 0 }}
      />
      <BackButton projectId={props.projectId} />
      <ModelTitle projectName={props.projectName} modelName={props.modelName} variant="compact" />
      <Box sx={{ flexShrink: 0 }}>
        <MiniTabs dense />
      </Box>
      <Box sx={{ flexGrow: 1 }} />
      <ModelToolbarActions
        projectId={props.projectId}
        projectSlug={props.projectSlug}
        modelId={props.modelId}
        isDeployed={props.isDeployed}
        lastDeployedAt={props.lastDeployedAt}
        readOnly={props.readOnly}
        variant="compact"
        renderRest={(actions: ToolbarDialogActions) => (
          <>
            <ViewAsPicker projectId={props.projectId} modelId={props.modelId} />
            <ModelAlertsBadge projectId={props.projectId} modelId={props.modelId} />
            <SearchButton />
            <HelpIconButton href={HELP_HREF} title={t("builder.helpTitle")} sx={iconButtonSx()} />
            <Tooltip title={t("modelHeader.more")}>
              <IconButton
                size="small"
                onClick={(e) => setMoreAnchor(e.currentTarget)}
                aria-label={t("modelHeader.more")}
                aria-haspopup="menu"
                aria-expanded={moreAnchor ? "true" : "false"}
                data-testid="btn-header-more"
                sx={iconButtonSx()}
              >
                <MoreHorizOutlinedIcon fontSize="small" />
              </IconButton>
            </Tooltip>
            <HeaderToggle />
            <Menu
              anchorEl={moreAnchor}
              open={Boolean(moreAnchor)}
              onClose={closeMore}
              anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "right" }}
              data-testid="header-more-menu"
              slotProps={{ paper: { sx: { minWidth: 280 } } }}
            >
              <MenuItem
                onClick={() => { closeMore(); props.onToggleEnabled(!props.modelEnabled); }}
                disabled={props.enabledTogglePending || props.readOnly}
                data-testid="menu-model-enabled"
              >
                <ListItemText>{t("modelBuilder.modelEnabled")}</ListItemText>
                <Switch
                  size="small"
                  edge="end"
                  checked={props.modelEnabled}
                  disabled={props.enabledTogglePending || props.readOnly}
                  tabIndex={-1}
                  inputProps={{ "aria-label": t("modelBuilder.modelEnabled"), readOnly: true }}
                />
              </MenuItem>
              {isSystemAdmin && (
                <>
                  <Divider />
                  <MenuItem data-testid="menu-license" onClick={() => { closeMore(); navigate("/system/license"); }}>
                    <ListItemIcon><WorkspacePremiumIcon fontSize="small" /></ListItemIcon>
                    <ListItemText>{t("nav.licenseEdition")}</ListItemText>
                  </MenuItem>
                  <MenuItem data-testid="menu-configuration" onClick={() => { closeMore(); navigate("/system/configuration"); }}>
                    <ListItemIcon><SettingsOutlinedIcon fontSize="small" /></ListItemIcon>
                    <ListItemText>{t("nav.configuration")}</ListItemText>
                  </MenuItem>
                </>
              )}
              <Divider />
              <MenuItem onClick={() => { closeMore(); actions.openVersions(); }}>
                <ListItemIcon><HistoryOutlinedIcon fontSize="small" /></ListItemIcon>
                <ListItemText>{t("builder.versionsTooltip")}</ListItemText>
              </MenuItem>
              {actions.openImportExport && (
                <MenuItem onClick={() => { closeMore(); actions.openImportExport?.(); }}>
                  <ListItemIcon><ImportExportOutlinedIcon fontSize="small" /></ListItemIcon>
                  <ListItemText>{t("modelBuilder.importExport")}</ListItemText>
                </MenuItem>
              )}
              <MenuItem onClick={() => { closeMore(); props.onOpenSettings(); }}>
                <ListItemIcon><SettingsOutlinedIcon fontSize="small" /></ListItemIcon>
                <ListItemText>{t("builder.settings")}</ListItemText>
              </MenuItem>
              <Divider />
              <NotificationBell menuItem />
              <MenuItem disabled disableRipple sx={{ minHeight: 40 }}><EditionBadge /></MenuItem>
              <LocaleSelector menuItem />
              <AccountMenuButton menuItem />
            </Menu>
          </>
        )}
      />
    </Box>
  );
}

function FullHeader(props: Props) {
  const t = useT();
  return (
    <Box data-testid="model-builder-header" data-variant="full" sx={{ borderBottom: 1, borderColor: "divider", bgcolor: "background.paper" }}>
      <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 1.5, px: 1.5, py: 0.75 }}>
        <BackButton projectId={props.projectId} />
        <ModelTitle projectName={props.projectName} modelName={props.modelName} variant="full" />
        <EnabledSwitch
          modelEnabled={props.modelEnabled}
          onToggleEnabled={props.onToggleEnabled}
          disabled={props.enabledTogglePending || props.readOnly}
        />
        <Box sx={{ flexGrow: 1 }} />
        <ModelToolbarActions
          projectId={props.projectId}
          projectSlug={props.projectSlug}
          modelId={props.modelId}
          isDeployed={props.isDeployed}
          lastDeployedAt={props.lastDeployedAt}
          readOnly={props.readOnly}
          variant="full"
          renderRest={(actions: ToolbarDialogActions) => (
            <>
              <Divider orientation="vertical" flexItem sx={{ mx: 0.5 }} />
              <SearchButton />
              <Tooltip title={t("builder.versionsTooltip")}>
                <IconButton size="small" onClick={actions.openVersions} aria-label={t("builder.versionsTooltip")} sx={iconButtonSx()}>
                  <HistoryOutlinedIcon fontSize="small" />
                </IconButton>
              </Tooltip>
              {actions.openImportExport && (
                <Tooltip title={t("modelBuilder.importExport")}>
                  <IconButton size="small" onClick={actions.openImportExport} aria-label={t("modelBuilder.importExport")} sx={iconButtonSx()}>
                    <ImportExportOutlinedIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
              )}
              <ModelAlertsBadge projectId={props.projectId} modelId={props.modelId} />
              <NotificationBell />
              <HelpIconButton href={HELP_HREF} title={t("builder.helpTitle")} sx={iconButtonSx()} />
              <Tooltip title={t("builder.settings")}>
                <IconButton size="small" onClick={props.onOpenSettings} aria-label={t("builder.settings")} sx={iconButtonSx()}>
                  <SettingsOutlinedIcon fontSize="small" />
                </IconButton>
              </Tooltip>
              <HeaderToggle />
            </>
          )}
        />
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 2, px: 1.5, borderTop: 1, borderColor: "divider", minHeight: 44 }}>
        <MiniTabs dense />
        <Box sx={{ flexGrow: 1 }} />
        <ViewAsPicker projectId={props.projectId} modelId={props.modelId} />
      </Box>
    </Box>
  );
}
