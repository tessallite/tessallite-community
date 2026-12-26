import { Component, type ErrorInfo, type ReactNode } from "react";
import { Box, Typography } from "@mui/material";
import { useChatContext } from "../providers/ChatProvider";

function BlockError() {
  const { t } = useChatContext();
  return (
    <Box sx={{ p: 2 }}>
      <Typography variant="body2" color="error">{t("chat.blockError")}</Typography>
    </Box>
  );
}

interface ErrorBoundaryProps {
  children: ReactNode;
  fallback?: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

export class ErrorBoundary extends Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  componentDidCatch(_error: Error, _info: ErrorInfo) {
    // Errors are silently caught — the fallback renders in place of the
    // broken subtree. No telemetry endpoint exists at this layer.
  }

  render() {
    if (this.state.hasError) {
      return this.props.fallback ?? <BlockError />;
    }
    return this.props.children;
  }
}
