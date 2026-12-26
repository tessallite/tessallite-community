import { useState } from "react";
import { Box, ButtonBase, Chip, IconButton, Tooltip, Typography } from "@mui/material";
import { useT } from "../../i18n";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutline";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import { useBuilderStore, type PanelId } from "../../store/builderStore";
import { useModelEditorStore, useModelNeedsSaveOrDeploy } from "../../store/useModelEditorStore";
import { safeLocalGet, safeLocalSet } from "../../utils/safeLocalStorage";
import { validationCounts } from "./validationCounts";

interface Props {
  tableCount: number;
  joinCount: number;
  dimCount: number;
  measCount: number;
  aggCount: number;
  sourceCount?: number;
  hierarchyCount?: number;
  pocketCount?: number;
  hasTarget?: boolean;
  selectedName?: string | null;
}

const STORAGE_KEY = "builder.statusbar.expanded";

export default function StatusBar({
  tableCount,
  joinCount,
  dimCount,
  measCount,
  aggCount,
  sourceCount = 0,
  hierarchyCount = 0,
  pocketCount = 0,
  hasTarget = false,
  selectedName,
}: Props) {
  const t = useT();
  // A deployment mismatch needs a warning. A model with no deployment yet
  // needs setup guidance, without claiming that a deployed version is serving.
  const needsSaveOrDeploy = useModelNeedsSaveOrDeploy();
  const hasDeployment = useModelEditorStore((s) => s.deployedVersion !== null);
  const deployedMismatch = needsSaveOrDeploy && hasDeployment;
  const issues = useBuilderStore((s) => s.validationIssues);
  const trayExpanded = useBuilderStore((s) => s.validationExpanded);
  const toggleTray = useBuilderStore((s) => s.toggleValidationExpanded);
  const openPanel = useBuilderStore((s) => s.navigateToPanel);
  // Redesign D12: collapsed by default, remembered like the toolbelt.
  const [expanded, setExpanded] = useState(() => safeLocalGet(STORAGE_KEY, "false") === "true");

  function toggleExpanded() {
    setExpanded((prev) => {
      const next = !prev;
      safeLocalSet(STORAGE_KEY, String(next));
      return next;
    });
  }

  const { errors: errorCount, warnings: warnCount, infos: infoCount, total } = validationCounts(issues);
  const hasIssues = total > 0;

  const clickable = hasIssues;
  const summaryLabel = hasIssues
    ? [
        errorCount > 0 ? t("statusBar.errorCount", { count: errorCount }) : null,
        warnCount > 0 ? t("statusBar.warningCount", { count: warnCount }) : null,
        infoCount > 0 ? t("statusBar.infoCount", { count: infoCount }) : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : t("statusBar.noValidationIssues");

  const counts: Array<{ key: string; label: string; panel: PanelId }> = [
    { key: "tables", panel: "sources", label: t("statusBar.tables", { count: tableCount }) },
    { key: "joins", panel: "joins", label: t("statusBar.joins", { count: joinCount }) },
    { key: "dimensions", panel: "dimensions", label: t("statusBar.dims", { count: dimCount }) },
    { key: "measures", panel: "measures", label: t("statusBar.measures", { count: measCount }) },
    { key: "aggregates", panel: "aggregates", label: t("statusBar.aggs", { count: aggCount }) },
    { key: "sources", panel: "sources", label: t("statusBar.sources", { count: sourceCount }) },
    { key: "hierarchies", panel: "hierarchies", label: t("statusBar.hierarchies", { count: hierarchyCount }) },
    { key: "pockets", panel: "pockets", label: t("statusBar.pockets", { count: pocketCount }) },
  ];
  const panelTitle: Record<string, string> = {
    sources: t("panels.sourcesTargets"),
    joins: t("panels.joins"),
    dimensions: t("panels.dimensions"),
    measures: t("panels.measures"),
    aggregates: t("panels.aggregates"),
    hierarchies: t("panels.hierarchies"),
    pockets: t("panels.pockets"),
  };

  // On the red stale-deployment bar the focus ring must stay visible.
  const focusRing = {
    "&.Mui-focusVisible": {
      outline: "2px solid",
      outlineColor: deployedMismatch ? "common.white" : "primary.main",
      outlineOffset: 1,
    },
  };

  return (
    <Box
      data-testid="statusbar"
      data-expanded={expanded ? "true" : "false"}
      data-needs-save-deploy={needsSaveOrDeploy ? "true" : "false"}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        px: 1.25,
        height: expanded ? 32 : 24,
        minHeight: expanded ? 32 : 24,
        borderTop: 1,
        borderColor: deployedMismatch ? "error.main" : "divider",
        bgcolor: deployedMismatch ? "error.main" : "grey.50",
        color: deployedMismatch ? "common.white" : "text.secondary",
        overflowX: "auto",
        overflowY: "hidden",
      }}
    >
      <ButtonBase
        onClick={toggleExpanded}
        aria-expanded={expanded ? "true" : "false"}
        data-testid="statusbar-toggle"
        sx={{ display: "flex", alignItems: "center", gap: 0.25, minHeight: 24, px: 0.5, borderRadius: 0.5, color: "inherit", flexShrink: 0, ...focusRing }}
      >
        {expanded ? <ExpandMoreIcon sx={{ fontSize: 16 }} /> : <ExpandLessIcon sx={{ fontSize: 16 }} />}
        {!expanded && (
          <Typography variant="caption" sx={{ lineHeight: 1.3, whiteSpace: "nowrap" }}>
            {t("statusBar.modelSummary")}
          </Typography>
        )}
        {expanded && (
          <Box component="span" sx={visuallyHiddenSx}>{t("statusBar.modelSummary")}</Box>
        )}
      </ButtonBase>
      {needsSaveOrDeploy ? (
        <Typography
          data-testid="statusbar-unsaved-label"
          variant="caption"
          sx={{ lineHeight: 1.3, fontWeight: 700, whiteSpace: "nowrap", color: "inherit" }}
        >
          {t(hasDeployment ? "modelSync.statusBarLabel" : "modelSync.notDeployed")}
        </Typography>
      ) : null}
      {expanded && (
        <>
          {counts.map((c) => (
            <Tooltip key={c.key} title={t("statusBar.openPanel", { panel: panelTitle[c.panel] })}>
              <ButtonBase
                onClick={() => openPanel(c.panel)}
                data-testid={`statusbar-count-${c.key}`}
                sx={{
                  minHeight: 24,
                  px: 0.25,
                  borderRadius: 0.5,
                  flexShrink: 0,
                  color: deployedMismatch ? "inherit" : "primary.main",
                  textDecoration: "underline dotted",
                  textUnderlineOffset: 3,
                  ...focusRing,
                }}
              >
                <Typography variant="caption" sx={{ lineHeight: 1.3, whiteSpace: "nowrap", color: "inherit" }}>
                  {c.label}
                </Typography>
              </ButtonBase>
            </Tooltip>
          ))}
          <Typography variant="caption" sx={{ lineHeight: 1.3, whiteSpace: "nowrap" }}>
            {hasTarget ? t("statusBar.targetSet") : t("statusBar.noTarget")}
          </Typography>
        </>
      )}
      <Box sx={{ flexGrow: 1 }} />
      {expanded && selectedName ? (
        <Typography variant="caption" sx={{ lineHeight: 1.3, fontStyle: "italic", whiteSpace: "nowrap" }}>
          {t("statusBar.selected", { name: selectedName })}
        </Typography>
      ) : null}
      <Chip
        data-testid="validation-summary"
        size="small"
        variant="outlined"
        color={errorCount > 0 ? "error" : warnCount > 0 ? "warning" : "default"}
        icon={
          errorCount > 0 ? (
            <ErrorOutlineIcon />
          ) : warnCount > 0 ? (
            <WarningAmberIcon />
          ) : infoCount > 0 ? (
            <InfoOutlinedIcon />
          ) : (
            <CheckCircleOutlineIcon />
          )
        }
        label={summaryLabel}
        onClick={clickable ? toggleTray : undefined}
        sx={{
          height: 20,
          flexShrink: 0,
          cursor: clickable ? "pointer" : "default",
          "& .MuiChip-label": { px: 0.75, fontSize: 11 },
          "& .MuiChip-icon": { fontSize: 14 },
        }}
        aria-label={clickable ? t("statusBar.toggleValidationTray") : t("statusBar.noValidationIssuesTray")}
      />
      {clickable ? (
        <IconButton
          size="small"
          onClick={toggleTray}
          sx={{ p: 0.25, flexShrink: 0 }}
          aria-label={trayExpanded ? t("statusBar.collapseValidationTray") : t("statusBar.expandValidationTray")}
        >
          {trayExpanded ? <ExpandLessIcon sx={{ fontSize: 14 }} /> : <ExpandMoreIcon sx={{ fontSize: 14 }} />}
        </IconButton>
      ) : null}
    </Box>
  );
}

const visuallyHiddenSx = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;
