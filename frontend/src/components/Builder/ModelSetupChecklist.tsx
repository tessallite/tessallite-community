import { useEffect, useState } from "react";
import { Box, IconButton, LinearProgress, Link, Paper, Tooltip, Typography } from "@mui/material";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutline";
import RadioButtonUncheckedIcon from "@mui/icons-material/RadioButtonUnchecked";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import CloseIcon from "@mui/icons-material/Close";
import { useConnections, usePersonas } from "../../api/hooks";
import { useBuilderStore, type PanelId } from "../../store/builderStore";
import { draftDeployBlock, useModelEditorStore } from "../../store/useModelEditorStore";
import { safeLocalGet, safeLocalSet } from "../../utils/safeLocalStorage";
import { useT } from "../../i18n";
import { palette } from "../../theme/tokens";

/** Event the Deploy step raises; the header's Deploy action listens for it. */
export const REQUEST_DEPLOY_EVENT = "model-builder-request-deploy";

export interface SetupInput {
  connections: number;
  tables: number;
  factTables: number;
  joins: number;
  dimensions: number;
  measures: number;
  factGroups: number;
  personas: number;
  deployed: boolean;
}

export type SetupStepId = "connect" | "tables" | "joins" | "fields" | "factGroups" | "secure" | "deploy";

export interface SetupStep {
  id: SetupStepId;
  done: boolean;
  /** Panel the Open link goes to; the Deploy step opens the Deploy action. */
  panel: PanelId | null;
}

/** The seven setup steps and when each is done (redesign spec 8, D9, item 9). */
export function setupSteps(m: SetupInput): SetupStep[] {
  return [
    { id: "connect", done: m.connections > 0, panel: "connections" },
    { id: "tables", done: m.tables > 0, panel: "sources" },
    { id: "joins", done: m.joins > 0, panel: "joins" },
    { id: "fields", done: m.dimensions > 0 && m.measures > 0, panel: "dimensions" },
    // A model with a single fact table needs no fact group.
    { id: "factGroups", done: m.factTables === 1 || m.factGroups > 0, panel: "fact-groups" },
    { id: "secure", done: m.personas > 0, panel: "personas" },
    { id: "deploy", done: m.deployed, panel: null },
  ];
}

const STEP_LABEL_KEYS: Record<SetupStepId, string> = {
  connect: "setupChecklist.steps.connect",
  tables: "setupChecklist.steps.tables",
  joins: "setupChecklist.steps.joins",
  fields: "setupChecklist.steps.fields",
  factGroups: "setupChecklist.steps.factGroups",
  secure: "setupChecklist.steps.secure",
  deploy: "setupChecklist.steps.deploy",
};

interface Props {
  projectId: string;
  modelId: string;
  counts: Omit<SetupInput, "connections" | "personas">;
  readOnly: boolean;
  /** Close for this visit; the page decides how long it stays closed (not stored). */
  onClose: () => void;
}

export default function ModelSetupChecklist(props: Props) {
  // Do not start the project connections query for a read-only visit.
  return props.readOnly ? null : <EditableChecklist {...props} />;
}

function EditableChecklist({ projectId, modelId, counts, onClose }: Props) {
  const t = useT();
  const openPanel = useBuilderStore((s) => s.navigateToPanel);
  const deployBlock = useModelEditorStore(draftDeployBlock);
  const storageKey = `builder.checklist.collapsed.${modelId}`;
  const [collapsed, setCollapsed] = useState(() => safeLocalGet(storageKey, "false") === "true");
  useEffect(() => {
    setCollapsed(safeLocalGet(storageKey, "false") === "true");
  }, [storageKey]);
  const connections = useConnections(projectId);
  const personas = usePersonas(projectId, modelId);

  const steps = setupSteps({
    ...counts,
    connections: connections.data?.length ?? 0,
    // The reserved built-in slug is locked by the persona owner. It is seeded
    // automatically, so only a configured business persona completes setup.
    personas: personas.data?.filter((persona) => persona.slug !== "technical").length ?? 0,
  });
  const done = steps.filter((s) => s.done).length;

  function toggle() {
    setCollapsed((prev) => {
      const next = !prev;
      safeLocalSet(storageKey, String(next));
      return next;
    });
  }

  function open(step: SetupStep) {
    if (step.panel) openPanel(step.panel);
    else window.dispatchEvent(new CustomEvent(REQUEST_DEPLOY_EVENT));
  }

  if (done === steps.length) return null;

  return (
    <Paper
      elevation={2}
      data-testid="model-setup-checklist"
      aria-label={t("setupChecklist.title")}
      sx={{ width: 300, borderRadius: 2, border: 1, borderColor: palette.slateBorder, overflow: "hidden" }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, px: 2, pt: 1.5, pb: 1 }}>
        <Typography variant="subtitle2" sx={{ fontWeight: 600, flexGrow: 1 }}>
          {t("setupChecklist.title")}
        </Typography>
        <Typography variant="caption" color="text.secondary" data-testid="setup-checklist-count">
          {t("setupChecklist.count", { done: String(done), total: String(steps.length) })}
        </Typography>
        <Tooltip title={collapsed ? t("builder.expand") : t("builder.collapse")}>
          <IconButton
            size="small"
            onClick={toggle}
            aria-expanded={collapsed ? "false" : "true"}
            aria-label={collapsed ? t("setupChecklist.expand") : t("setupChecklist.collapse")}
          >
            {collapsed ? <ExpandMoreIcon fontSize="small" /> : <ExpandLessIcon fontSize="small" />}
          </IconButton>
        </Tooltip>
        <Tooltip title={t("setupChecklist.close")}>
          <IconButton size="small" onClick={onClose} aria-label={t("setupChecklist.close")} data-testid="setup-checklist-close">
            <CloseIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      </Box>
      <LinearProgress
        variant="determinate"
        value={(done / steps.length) * 100}
        aria-hidden="true"
        sx={{ mx: 2, mb: collapsed ? 1.5 : 1, height: 4, borderRadius: 2 }}
      />
      {!collapsed && (
        <Box component="ul" sx={{ listStyle: "none", m: 0, px: 1, pb: 1 }}>
          {steps.map((step) => {
            const label = t(STEP_LABEL_KEYS[step.id]);
            const deployBlocked = step.id === "deploy" ? deployBlock : null;
            return (
              <Box
                component="li"
                key={step.id}
                data-testid={`setup-step-${step.id}`}
                data-done={step.done ? "true" : "false"}
                sx={(th) => ({
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1,
                  height: 32,
                  borderRadius: 1,
                  bgcolor: step.done ? "transparent" : th.palette.mode === "dark" ? "action.hover" : palette.mint,
                })}
              >
                {step.done ? (
                  <CheckCircleOutlineIcon fontSize="small" sx={{ color: "primary.main" }} />
                ) : (
                  <RadioButtonUncheckedIcon fontSize="small" sx={{ color: "text.secondary" }} />
                )}
                <Typography
                  variant="body2"
                  sx={{ flexGrow: 1, fontSize: 13, color: step.done ? "text.secondary" : "text.primary" }}
                >
                  {label}
                  <Box component="span" sx={visuallyHidden}>
                    {` ${step.done ? t("setupChecklist.stateDone") : t("setupChecklist.stateNotDone")}`}
                  </Box>
                </Typography>
                {!step.done && (
                  <Tooltip title={deployBlocked ? t(deployBlocked) : ""}>
                    <span>
                      <Link
                        component="button"
                        type="button"
                        onClick={() => open(step)}
                        disabled={Boolean(deployBlocked)}
                        aria-label={t("setupChecklist.openStep", { step: label })}
                        sx={{ fontSize: 13, fontWeight: 600, opacity: deployBlocked ? 0.5 : 1 }}
                      >
                        {t("setupChecklist.open")}
                      </Link>
                    </span>
                  </Tooltip>
                )}
              </Box>
            );
          })}
        </Box>
      )}
    </Paper>
  );
}

const visuallyHidden = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;
