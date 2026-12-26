import { useState, useCallback, createContext, useContext, ReactNode } from 'react';
import { Box, Typography, IconButton, Button } from '@mui/material';
import { Close as CloseIcon, CheckCircleOutline, ErrorOutline, InfoOutlined, WarningAmberOutlined } from '@mui/icons-material';
import { strings } from '../../i18n/strings';
import { tokens } from '../../theme';

type ToastSeverity = 'success' | 'error' | 'info' | 'warning';

export const MAX_ACTIVE_TOASTS = 3;

export interface ToastOptions {
  /** Stable incident identity. A newer notification with the same key replaces the older one. */
  key?: string;
  actionLabel?: string;
  onAction?: () => void;
}

/**
 * Bug-6734: one policy for every toast, enforced here so no call site can
 * override or forget. success/info auto-dismiss in 5 000 ms; warnings in
 * 10 000 ms; errors persist until the user clicks the close control.
 */
export const AUTO_DISMISS_MS: Record<ToastSeverity, number | null> = {
  success: 5000,
  info: 5000,
  warning: 10000,
  error: null,
};

interface Toast {
  id: string;
  key?: string;
  message: string;
  severity: ToastSeverity;
  actionLabel?: string;
  onAction?: () => void;
}

interface ToastContextValue {
  showToast: (message: string, severity?: ToastSeverity, options?: ToastOptions) => void;
  resolveToast: (key: string) => void;
  toasts: Toast[];
  dismissToast: (id: string) => void;
}

const ToastContext = createContext<ToastContextValue>({
  showToast: () => {},
  resolveToast: () => {},
  toasts: [],
  dismissToast: () => {},
});

export function useToast(): Pick<ToastContextValue, 'showToast' | 'resolveToast'> {
  const { showToast, resolveToast } = useContext(ToastContext);
  return { showToast, resolveToast };
}

const severityStyles: Record<ToastSeverity, { bg: string; border: string; icon: ReactNode }> = {
  success: {
    bg: tokens.colorPrimaryBg,
    border: tokens.colorPrimary,
    icon: <CheckCircleOutline sx={{ fontSize: 14, color: tokens.colorPrimary }} />,
  },
  error: {
    bg: tokens.colorRedBg,
    border: tokens.colorRed,
    icon: <ErrorOutline sx={{ fontSize: 14, color: tokens.colorRed }} />,
  },
  info: {
    bg: tokens.colorSubtleFill,
    border: tokens.colorGoldDark,
    icon: <InfoOutlined sx={{ fontSize: 14, color: tokens.colorGoldDark }} />,
  },
  warning: {
    bg: tokens.colorGoldBg,
    border: '#ed6c02',
    icon: <WarningAmberOutlined sx={{ fontSize: 14, color: '#ed6c02' }} />,
  },
};

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  const showToast = useCallback((message: string, severity: ToastSeverity = 'info', options: ToastOptions = {}) => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    setToasts(prev => {
      const withoutPriorIncident = options.key
        ? prev.filter(toast => toast.key !== options.key)
        : prev;
      return [
        ...withoutPriorIncident,
        {
          id,
          key: options.key,
          message,
          severity,
          actionLabel: options.actionLabel,
          onAction: options.onAction,
        },
      ].slice(-MAX_ACTIVE_TOASTS);
    });
    const dismissMs = AUTO_DISMISS_MS[severity];
    if (dismissMs !== null) {
      setTimeout(() => {
        setToasts(prev => prev.filter(toast => toast.id !== id));
      }, dismissMs);
    }
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts(prev => prev.filter(toast => toast.id !== id));
  }, []);

  const resolveToast = useCallback((key: string) => {
    setToasts(prev => prev.filter(toast => toast.key !== key));
  }, []);

  return (
    <ToastContext.Provider value={{ showToast, resolveToast, toasts, dismissToast }}>
      {children}
    </ToastContext.Provider>
  );
}

/**
 * R7-06 / Bug-10181: one bounded, in-flow notification region for the compact
 * add-in. It reserves space instead of covering task-pane controls.
 *
 * Bug-9884: aria-live stays mounted from the first render so screen readers
 * announce outcomes that exist only in this region.
 */
export function ToastViewport() {
  const { toasts, dismissToast } = useContext(ToastContext);
  return (
    <Box
      data-testid="toast-viewport"
      data-layout="in-flow"
      aria-live="polite"
      aria-atomic="false"
      sx={{
        flexShrink: 0,
        maxHeight: '30vh',
        overflowY: 'auto',
        display: 'flex',
        flexDirection: 'column',
        gap: 0.5,
        px: 1,
        py: toasts.length > 0 ? 0.5 : 0,
      }}
    >
      {toasts.map(toast => {
        const style = severityStyles[toast.severity];
        return (
          <Box
            key={toast.id}
            role={toast.severity === 'error' ? 'alert' : 'status'}
            sx={{
              flexShrink: 0,
              display: 'flex',
              alignItems: 'flex-start',
              gap: 1,
              p: 0.75,
              pr: 0.5,
              borderRadius: 1,
              bgcolor: style.bg,
              borderLeft: `3px solid ${style.border}`,
              boxShadow: '0 2px 6px rgba(0,0,0,0.12)',
            }}
          >
            <Box sx={{ display: 'flex', pt: 0.125 }}>{style.icon}</Box>
            {/*
              Bug-10100: a long refusal (the non-additive local-PivotTable
              message names every offending measure) has to stay readable in a
              ~320px task pane. `minWidth: 0` lets the flex item shrink so the
              text wraps instead of pushing the close control out, and
              `overflowWrap: 'anywhere'` breaks a single long token — a measure
              or model name with no spaces — instead of overflowing the pane
              sideways. `whiteSpace: 'pre-line'` is deliberately NOT used: these
              messages are prose, not preformatted.
            */}
            <Typography
              data-testid="toast-message"
              sx={{
                flex: 1,
                minWidth: 0,
                fontSize: 11,
                lineHeight: 1.35,
                color: tokens.colorCharcoal,
                overflowWrap: 'anywhere',
              }}
            >
              {toast.message}
            </Typography>
            {toast.actionLabel && toast.onAction && (
              <Button
                size="small"
                onClick={() => {
                  dismissToast(toast.id);
                  toast.onAction?.();
                }}
                sx={{ minWidth: 'auto', p: 0.25, fontSize: 10, textTransform: 'none' }}
              >
                {toast.actionLabel}
              </Button>
            )}
            <IconButton size="small" aria-label={strings.common.close} onClick={() => dismissToast(toast.id)} sx={{ p: 0.25 }}>
              <CloseIcon sx={{ fontSize: 12, color: tokens.colorTextSecondary }} />
            </IconButton>
          </Box>
        );
      })}
    </Box>
  );
}
