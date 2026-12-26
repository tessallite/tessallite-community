import { Alert, Box, Button, Typography } from "@mui/material";
import { Component, type ReactNode } from "react";
import { fillMessage, I18nContext } from "../../i18n";
import { isChunkLoadError, ScreenError } from "../ChunkErrorBoundary";
import en from "../../i18n";

type Props = { children: ReactNode; panelName?: string };
type State = { error: Error | null };

export default class PanelErrorBoundary extends Component<Props, State> {
  static contextType = I18nContext;
  declare context: React.ContextType<typeof I18nContext>;

  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  reset = () => this.setState({ error: null });

  render() {
    const msgs = (this.context ?? en) as Record<string, string>;
    const t = (key: string, vars?: Record<string, string>) => {
      const text = msgs[key] ?? (en as Record<string, string>)[key] ?? key;
      return vars ? fillMessage(msgs, text, vars) : text;
    };
    if (!this.state.error) return this.props.children;
    if (isChunkLoadError(this.state.error)) return <ScreenError error={this.state.error} />;
    const label = this.props.panelName ?? t("builder.panelFallback");
    return (
      <Box sx={{ p: 2 }}>
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={this.reset}>
              {t("common.retry")}
            </Button>
          }
        >
          <Typography variant="body2" fontWeight={600} gutterBottom>
            {t("errors.panelFailedToRender", { panel: label })}
          </Typography>
        </Alert>
      </Box>
    );
  }
}
