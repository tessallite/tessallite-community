import { Alert, Box, Button } from "@mui/material";
import { Component, type ReactNode } from "react";
import { useT } from "../i18n";

type State = { error: unknown };

export function isChunkLoadError(err: unknown): boolean {
  if (!(err instanceof Error)) return false;
  const m = err.message ?? "";
  return (
    m.includes("Failed to fetch dynamically imported module") ||
    m.includes("Importing a module script failed") ||
    m.includes("error loading dynamically imported module")
  );
}

export function ScreenError({ error }: State) {
  const t = useT();
  const chunk = isChunkLoadError(error);
  return (
    <Box sx={{ p: 3, maxWidth: 720, mx: "auto" }}>
      <Alert
        severity={chunk ? "warning" : "error"}
        action={
          <Button color="inherit" size="small" onClick={() => window.location.reload()}>
            {t("common.reload")}
          </Button>
        }
      >
        {t(chunk ? "errors.newerVersionAvailable" : "errors.somethingWentWrong")}
      </Alert>
    </Box>
  );
}

export default class ChunkErrorBoundary extends Component<{ children: ReactNode }, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: unknown): State {
    return { error: error ?? new Error() };
  }

  render() {
    return this.state.error === null ? this.props.children : <ScreenError error={this.state.error} />;
  }
}
