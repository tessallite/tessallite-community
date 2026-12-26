// Local fonts — bundled at build time, no CDN required (airgapped compatible)
import "@fontsource/inter/400.css";
import "@fontsource/inter/500.css";
import "@fontsource/inter/600.css";
import "@fontsource/inter/700.css";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/500.css";
import "@fontsource/jetbrains-mono/600.css";
import "@fontsource/jetbrains-mono/700.css";

import React, { useEffect, useMemo, useState } from "react";
import ReactDOM from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { queryClient } from "./api/queryClient";
import createCache from "@emotion/cache";
import { CacheProvider } from "@emotion/react";
import { CssBaseline, ThemeProvider, createTheme } from "@mui/material";
import type { PaletteMode } from "@mui/material";
import rtlPlugin from "stylis-plugin-rtl";
import { palette, darkPalette, font } from "./theme/tokens";
import App from "./App";
import StaleBundleGuard from "./components/StaleBundleGuard";
import { safeLocalGet } from "./utils/safeLocalStorage";
import { isBrandingColour } from "./utils/brandingColour";
import { BRANDING_CHANGED_EVENT } from "./utils/brandingEvents";
import type { BrandingConfig } from "./api/client";
import { useBuilderStore } from "./store/builderStore";
import { localeDirection, type ThemeDirection } from "./theme/direction";

const KEY_THEME = "builder.settings.theme";
const SETTINGS_CHANGED_EVENT = "builder-settings-changed";

type ThemePreference = "system" | "light" | "dark";

function readThemePreference(): ThemePreference {
  if (typeof window === "undefined") {
    return "light";
  }
  try {
    const value = localStorage.getItem(KEY_THEME);
    if (value === "light" || value === "dark") {
      return value;
    }
    if (value === "system") {
      localStorage.removeItem(KEY_THEME);
    }
  } catch {
    console.warn('Could not read localStorage key "builder.settings.theme", using default.');
  }
  return "light";
}

function systemPrefersDark(): boolean {
  if (typeof window === "undefined" || !window.matchMedia) {
    return false;
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

const ltrCache = createCache({ key: "mui" });
const rtlCache = createCache({ key: "mui-rtl", stylisPlugins: [rtlPlugin] });

function buildBrandTheme(
  mode: PaletteMode,
  direction: ThemeDirection,
  branding?: BrandingConfig | null,
) {
  const light = mode === "light";
  const primaryMain = isBrandingColour(branding?.primary_color)
    ? branding.primary_color
    : light ? palette.primaryGreen : "#34A069";
  const secondaryMain = isBrandingColour(branding?.secondary_color)
    ? branding.secondary_color
    : "#D4AF37";
  const fontFamily = branding?.font_family || font.sans;
  return createTheme({
    direction,
    palette: light
      ? {
          mode: "light",
          primary:    { main: primaryMain, contrastText: palette.white },
          secondary:  { main: secondaryMain, contrastText: palette.charcoal },
          warning:    { main: "#A67C00", light: "#FFF8E1", dark: "#7A5800" },
          info:       { main: primaryMain, light: palette.mint, dark: palette.primaryGreenDark },
          text:       { primary: palette.charcoal,  secondary: palette.textSecondary },
          background: { default: palette.mint,      paper: palette.white },
          divider:    palette.slateBorder,
        }
      : {
          mode: "dark",
          primary:    { main: primaryMain,  contrastText: palette.white },
          secondary:  { main: secondaryMain, contrastText: "#1A1A1A" },
          warning:    { main: "#D4AF37", light: "#3D3520", dark: "#A67C00" },
          info:       { main: primaryMain, light: "#1A2820", dark: "#004E25" },
          text:       { primary: darkPalette.charcoal, secondary: darkPalette.textSecondary },
          background: { default: "#1A2820", paper: darkPalette.paper },
          divider:    darkPalette.divider,
        },
    components: {
      MuiCssBaseline: {
        styleOverrides: {
          "@media (prefers-reduced-motion: reduce)": {
            "*, *::before, *::after": {
              animationDuration: "0.01ms !important",
              animationIterationCount: "1 !important",
              transitionDuration: "0.01ms !important",
              scrollBehavior: "auto !important",
            },
          },
        },
      },
    },
    typography: {
      fontFamily,
    },
  });
}

export function Root() {
  const [preference, setPreference] = useState<ThemePreference>(() => readThemePreference());
  const [prefersDark, setPrefersDark] = useState<boolean>(() => systemPrefersDark());
  const [branding, setBranding] = useState<BrandingConfig | null>(null);
  const [tenantId, setTenantId] = useState(() => safeLocalGet("tenant_id", ""));
  const displayLocale = useBuilderStore((s) => s.displayLocale);

  useEffect(() => {
    const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    const onMediaChange = (e: MediaQueryListEvent) => setPrefersDark(e.matches);
    if (media) {
      setPrefersDark(media.matches);
      media.addEventListener("change", onMediaChange);
    }

    const refreshPreference = () => setPreference(readThemePreference());
    const refreshTenant = () => setTenantId(safeLocalGet("tenant_id", ""));
    window.addEventListener("storage", refreshPreference);
    window.addEventListener("storage", refreshTenant);
    window.addEventListener(SETTINGS_CHANGED_EVENT, refreshPreference);
    window.addEventListener(BRANDING_CHANGED_EVENT, refreshTenant);

    return () => {
      if (media) {
        media.removeEventListener("change", onMediaChange);
      }
      window.removeEventListener("storage", refreshPreference);
      window.removeEventListener("storage", refreshTenant);
      window.removeEventListener(SETTINGS_CHANGED_EVENT, refreshPreference);
      window.removeEventListener(BRANDING_CHANGED_EVENT, refreshTenant);
    };
  }, []);

  // Branding is fetched by useTenantBranding inside the server-validated
  // route. The theme consumes that same cache; public startup must never make
  // a protected request just because a tenant was remembered in localStorage.
  useEffect(() => {
    const refreshBranding = () => {
      setBranding(tenantId
        ? queryClient.getQueryData<BrandingConfig>(["branding", tenantId]) ?? null
        : null);
    };
    refreshBranding();
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.query.queryKey[0] === "branding" && event.query.queryKey[1] === tenantId) {
        refreshBranding();
      }
    });
  }, [tenantId]);

  const paletteMode: PaletteMode =
    preference === "dark" ? "dark" : preference === "light" ? "light" : prefersDark ? "dark" : "light";
  const direction = localeDirection(displayLocale);
  const theme = useMemo(() => buildBrandTheme(paletteMode, direction, branding), [paletteMode, direction, branding]);
  const emotionCache = direction === "rtl" ? rtlCache : ltrCache;

  return (
    <QueryClientProvider client={queryClient}>
      <CacheProvider value={emotionCache}>
        <ThemeProvider theme={theme}>
          <CssBaseline />
          <StaleBundleGuard />
          <App />
        </ThemeProvider>
      </CacheProvider>
    </QueryClientProvider>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>
);
