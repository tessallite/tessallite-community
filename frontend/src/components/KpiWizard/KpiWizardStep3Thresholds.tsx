import { Box, Typography } from "@mui/material";
import { useT } from "../../i18n";
import type { KpiPresentationMeta } from "../../api/types";
import { KpiThresholdEditor } from "../KpiBusinessBuilder/KpiThresholdEditor";
import type { KpiWizardFormState } from "./types";

interface Props {
  form: KpiWizardFormState;
  projectId?: string;
  modelId?: string;
  savedBands?: KpiPresentationMeta["bands"];
  onChange: (patch: Partial<KpiWizardFormState>) => void;
}

export default function KpiWizardStep3Thresholds({ form, projectId, modelId, savedBands, onChange }: Props) {
  const t = useT();

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
      <Typography variant="h6">{t("kpis.wizard.v2.thresholdsTitle")}</Typography>
      <Typography variant="body2" color="text.secondary">
        {t("kpis.wizard.v2.thresholdsSubtitle")}
      </Typography>
      <KpiThresholdEditor
        meta={form.presentation_meta}
        savedBands={savedBands}
        direction={form.direction}
        target={form.target_type === "static" ? form.target_value : null}
        dynamicTarget={["expression", "measure", "prior_period"].some((type) => type === form.target_type)}
        projectId={projectId}
        modelId={modelId}
        onChange={(presentation_meta) => onChange({ presentation_meta })}
        showHeading={false}
      />
    </Box>
  );
}
