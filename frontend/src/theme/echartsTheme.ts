import { useMediaQuery, useTheme } from "@mui/material";
import { darkPalette, palette, font } from "./tokens";

function chartTheme(dark: boolean) {
  const colors = dark ? darkPalette : palette;
  const paper = dark ? darkPalette.paper : palette.white;
  const divider = dark ? darkPalette.divider : palette.slateBorder;
  const splitLineColor = dark ? divider : "#E8ECE9";
  return {
    color: [
      palette.primaryGreen,
      "#34A069",
      "#D4AF37",
      "#7B3FA0",
      "#3A5EA8",
      "#B8960C",
      "#4A1870",
      "#1A2D5A",
    ],

    backgroundColor: "transparent",

    textStyle: {
      fontFamily: font.sans,
      color: colors.textSecondary,
      fontSize: 11,
    },

    title: {
      textStyle: {
        fontFamily: font.sans,
        fontWeight: 600,
        fontSize: 14,
        color: colors.charcoal,
      },
      subtextStyle: {
        fontFamily: font.sans,
        fontWeight: 400,
        fontSize: 11,
        color: colors.textSecondary,
      },
    },

    legend: {
      textStyle: {
        fontFamily: font.sans,
        fontWeight: 500,
        color: colors.textSecondary,
      },
      pageTextStyle: { color: colors.textSecondary },
    },

    tooltip: {
      backgroundColor: paper,
      borderColor: divider,
      borderWidth: 1,
      textStyle: {
        fontFamily: font.sans,
        color: colors.charcoal,
        fontSize: 12,
      },
      extraCssText:
        "border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.08); padding: 8px 12px;",
    },

    categoryAxis: {
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        fontFamily: font.sans,
        fontWeight: 500,
        fontSize: 10,
        color: colors.textSecondary,
      },
      splitLine: { show: false },
    },
    valueAxis: {
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        fontFamily: font.sans,
        fontWeight: 500,
        fontSize: 10,
        color: colors.textSecondary,
      },
      splitLine: {
        lineStyle: { color: splitLineColor, width: 1, type: "dashed" },
      },
    },
    logAxis: {
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        fontFamily: font.sans,
        fontWeight: 500,
        fontSize: 10,
        color: colors.textSecondary,
      },
      splitLine: {
        lineStyle: { color: splitLineColor, width: 1, type: "dashed" },
      },
    },
    timeAxis: {
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        fontFamily: font.sans,
        fontWeight: 500,
        fontSize: 10,
        color: colors.textSecondary,
      },
      splitLine: { show: false },
    },

    radar: {
      axisLine: { lineStyle: { color: divider } },
      splitLine: { lineStyle: { color: splitLineColor } },
      splitArea: null,
      axisLabel: {
        fontFamily: font.sans,
        color: colors.textSecondary,
      },
    },

    gauge: {
      axisLine: {
        lineStyle: {
          width: 16,
        },
      },
      axisTick: {
        distance: -16,
        length: 6,
        lineStyle: { color: colors.textSecondary, width: 1 },
      },
      splitLine: {
        distance: -16,
        length: 12,
        lineStyle: { color: colors.textSecondary, width: 1.5 },
      },
      axisLabel: {
        fontFamily: font.sans,
        fontSize: 9,
        fontWeight: 500,
        color: colors.textSecondary,
      },
      anchor: {
        show: true,
        showAbove: true,
        size: 14,
        itemStyle: {
          borderWidth: 2,
          borderColor: colors.charcoal,
        },
      },
      title: {
        fontFamily: font.sans,
        fontSize: 11,
        fontWeight: 500,
        color: colors.textSecondary,
      },
      detail: {
        fontFamily: font.sans,
        fontWeight: 700,
        fontSize: 20,
        color: colors.charcoal,
        offsetCenter: [0, "45%"],
        valueAnimation: true,
      },
    },

    bar: {
      itemStyle: {
        borderRadius: [4, 4, 0, 0],
      },
      barWidth: "60%",
    },

    line: {
      itemStyle: { borderWidth: 2 },
      lineStyle: { width: 2.5 },
      symbolSize: 6,
      symbol: "circle",
      smooth: true,
    },

    scatter: {
      itemStyle: {
        borderWidth: 2,
        borderColor: paper,
      },
    },

    pie: {
      itemStyle: {
        borderColor: paper,
        borderWidth: 2,
      },
      label: {
        fontFamily: font.sans,
        fontWeight: 500,
        fontSize: 11,
        color: colors.textSecondary,
      },
    },

    markPoint: {
      label: {
        fontFamily: font.sans,
        fontWeight: 600,
        color: colors.charcoal,
      },
    },
  };
}

// Keep the set bounded across re-renders, preference changes and concurrent
// chat and scorecard charts: shared UI registers chat themes by identity.
function themeSet(dark: boolean, still: boolean) {
  const base = chartTheme(dark);
  const theme = still ? { ...base, animation: false } : base;
  // Scorecard charts draw on the card. A chat chart and its exported image need
  // an opaque canvas; shared UI supplies the light one.
  return { theme, chatTheme: dark ? { ...theme, backgroundColor: darkPalette.paper } : theme };
}
const light = themeSet(false, false);
const dark = themeSet(true, false);
const stillLight = themeSet(false, true);
const stillDark = themeSet(true, true);

export function useChartTheme() {
  const isDark = useTheme().palette.mode === "dark";
  const reduced = useMediaQuery("(prefers-reduced-motion: reduce)");
  const themes = isDark ? (reduced ? stillDark : dark) : (reduced ? stillLight : light);
  return { ...themes, colors: isDark ? darkPalette : palette };
}
