import { Alert, Button } from "@mui/material";
import VisibilityOutlinedIcon from "@mui/icons-material/VisibilityOutlined";
import { useBuilderWorkingScope } from "../../../api/hooks";
import type { Dimension } from "../../../api/types";
import { useBuilderStore } from "../../../store/builderStore";
import { useT } from "../../../i18n";
import { ui } from "../../../theme/tokens";
import { summarizeDefaultFilters } from "../personaOverlay";

/**
 * Shown under the Model Builder header on persona-scoped tabs when View as has a
 * persona selected. On the canvas it also states what the persona view
 * hides, as the floating canvas picker did before it moved to the header.
 */
export default function PersonaViewBanner({ projectId, modelId, dimensions = [] }: {
  projectId: string;
  modelId: string;
  dimensions?: readonly Pick<Dimension, "id" | "name" | "display_name">[];
}) {
  const t = useT();
  const working = useBuilderWorkingScope(projectId, modelId, [], false);
  const persona = working.selectedPersona;
  const miniTab = useBuilderStore((s) => s.miniTab);
  const readout = useBuilderStore((s) => s.canvasScopeReadout);
  const details: string[] = [];
  if (miniTab === "canvas") {
    if (readout && readout.hiddenTables > 0) {
      details.push(t("canvas.hiddenCount", { count: String(readout.hiddenTables) }));
    }
    if (readout && readout.excludedFields > 0) {
      details.push(t("workingTarget.excludedFields", { count: readout.excludedFields }));
    }
    const filters = working.model.data?.caller_can_author
      ? summarizeDefaultFilters(persona?.default_filters, dimensions)
      : [];
    if (filters.length > 0) {
      details.push(t("canvas.defaultFilterScope", { filters: filters.join("; ") }));
    } else if (persona?.has_mandatory_filters) {
      details.push(t("canvas.mandatoryFiltersApply"));
    }
  }
  if (!working.personaId) {
    // A fact group alone also narrows the canvas; say what it hides.
    if (details.length === 0) return null;
    return (
      <Alert
        severity="info"
        role="status"
        data-testid="canvas-scope-readout"
        sx={{ borderRadius: 0, py: 0, "& .MuiAlert-message": { py: 0.5, fontSize: 13 } }}
      >
        {details.join(" · ")}
      </Alert>
    );
  }
  const name = persona?.name ?? t("viewAs.selectedPersona");
  return (
    <Alert
      role="status"
      data-testid="persona-view-banner"
      icon={<VisibilityOutlinedIcon fontSize="small" sx={{ color: ui.goldDark }} />}
      action={
        <Button color="inherit" size="small" onClick={() => working.setPersonaId(null)} data-testid="exit-persona-view" sx={{ textTransform: "none", fontWeight: 600 }}>
          {t("viewAs.exit")}
        </Button>
      }
      sx={{
        borderRadius: 0,
        minHeight: 36,
        py: 0,
        alignItems: "center",
        bgcolor: ui.goldLight,
        color: ui.goldDark,
        borderBottom: 1,
        borderColor: "divider",
        "& .MuiAlert-message": { py: 0.5, fontSize: 13 },
        "& .MuiAlert-action": { py: 0 },
      }}
    >
      {t("viewAs.banner", { persona: name })}
      {details.length > 0 ? ` ${details.join(" · ")}` : ""}
    </Alert>
  );
}
