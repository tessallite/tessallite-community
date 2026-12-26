import { useState } from "react";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Container,
  Link,
  Paper,
  Step,
  StepLabel,
  Stepper,
  Typography,
} from "@mui/material";
import { authApi } from "../../api/client";
import { useSessionGuard } from "../../api/auth";
import type { User } from "../../api/types";
import { useT } from "../../i18n";
import WelcomeStep from "./steps/WelcomeStep";
import SourceStep from "./steps/SourceStep";
import ModelStep from "./steps/ModelStep";
import QueryStep from "./steps/QueryStep";
import ConnectBIStep from "./steps/ConnectBIStep";

export default function WelcomeWizard() {
  const t = useT();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const [activeStep, setActiveStep] = useState(0);
  const [completing, setCompleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const STEPS = [
    { label: t("wizard.stepLabel.welcome"), component: WelcomeStep },
    { label: t("wizard.stepLabel.addSources"), component: SourceStep, panel: "sources", action: t("wizard.openSources") },
    { label: t("wizard.stepLabel.buildModel"), component: ModelStep, panel: "measures", action: t("wizard.openMeasures") },
    { label: t("wizard.stepLabel.runQuery"), component: QueryStep, panel: "measure-query", action: t("wizard.openQuery") },
    { label: t("wizard.stepLabel.connectBI"), component: ConnectBIStep, panel: "endpoints", action: t("wizard.openEndpoints") },
  ];

  const isLast = activeStep === STEPS.length - 1;
  const { component: StepComponent, panel, action } = STEPS[activeStep];

  // Bug-7447: only navigate and update cache when the server POST succeeds.
  // On failure, restore `completing`, retain the current step, and show a
  // localized retryable error instead of trapping the user in a redirect
  // loop between the wizard and App.tsx's onboarding guard.
  async function markOnboardingDone() {
    setError(null);
    try {
      await authApi.completeOnboarding();
      if (!isCurrentSession()) return;
    } catch {
      setCompleting(false);
      setError(t("wizard.completeFailed"));
      return;
    }
    qc.setQueryData<User>(["me"], (old) =>
      old ? { ...old, has_completed_onboarding: true } : old,
    );
    await qc.invalidateQueries({ queryKey: ["me"] });
    if (!isCurrentSession()) return;
    navigate("/", { replace: true });
  }

  async function handleFinish() {
    setCompleting(true);
    await markOnboardingDone();
  }

  async function handleSkipAll() {
    setCompleting(true);
    await markOnboardingDone();
  }

  return (
    // The shell clips its content, so the tour scrolls itself on short screens.
    <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
      <Container maxWidth="md" sx={{ py: 4 }}>
        <Paper sx={{ p: 4 }}>
          <Typography variant="h5" gutterBottom>
            {t("nav.welcomeTour")}
          </Typography>

          <Stepper activeStep={activeStep} sx={{ mb: 4 }}>
            {STEPS.map((s) => (
              <Step key={s.label}>
                <StepLabel>{s.label}</StepLabel>
              </Step>
            ))}
          </Stepper>

          <Box sx={{ minHeight: 240, mb: 3 }}>
            <StepComponent />
            {panel && (
              <Box sx={{ mt: 2 }}>
                <Typography variant="body2">{t("wizard.chooseModel")}</Typography>
                <Button component={RouterLink} to={`/?tour=${panel}`} target="_blank" rel="noopener">
                  {action}
                </Button>
              </Box>
            )}
          </Box>

          {error && (
            <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>
              {error}
            </Alert>
          )}

          <Box display="flex" justifyContent="space-between" alignItems="center">
            <Link
              component="button"
              variant="body2"
              color="text.secondary"
              onClick={handleSkipAll}
              disabled={completing}
              sx={{ textDecoration: "none" }}
            >
              {t("wizard.skipAll")}
            </Link>

            <Box display="flex" gap={1}>
              <Button
                disabled={activeStep === 0}
                onClick={() => setActiveStep((s) => s - 1)}
              >
                {t("wizard.back")}
              </Button>
              {activeStep < STEPS.length - 1 && (
                <Button
                  variant="text"
                  onClick={() => setActiveStep((s) => s + 1)}
                >
                  {t("wizard.skip")}
                </Button>
              )}
              {isLast ? (
                <Button
                  variant="contained"
                  onClick={handleFinish}
                  disabled={completing}
                >
                  {t("wizard.finish")}
                </Button>
              ) : (
                <Button
                  variant="contained"
                  onClick={() => setActiveStep((s) => s + 1)}
                >
                  {t("wizard.next")}
                </Button>
              )}
            </Box>
          </Box>
        </Paper>
      </Container>
    </Box>
  );
}
