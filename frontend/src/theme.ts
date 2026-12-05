export type ThemeMode = "dark" | "light";

export const THEME_STORAGE_KEY = "ns_radar_theme_v1";

export function readStoredTheme(): ThemeMode {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === "light" || raw === "dark") {
      return raw;
    }
  } catch {
    // ignore storage errors
  }
  return "dark";
}

export function applyTheme(theme: ThemeMode): void {
  if (typeof document !== "undefined") {
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
  }
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // ignore storage errors
  }
}

export interface ChartThemePalette {
  tooltipBg: string;
  tooltipBorder: string;
  tooltipText: string;
  tooltipMuted: string;
  legendText: string;
  axisLine: string;
  axisLabel: string;
  splitLine: string;
  zoomBorder: string;
  zoomBg: string;
  zoomFiller: string;
  zoomAccent: string;
  askPointFill: string;
  askPointBorder: string;
  bidPointFill: string;
  bidPointBorder: string;
  askLine: string;
  bidLine: string;
  accentCyan: string;
  accentAmber: string;
  compareColors: readonly [string, string, string, string];
  pieBorder: string;
  piePalette: readonly string[];
}

export function getChartThemePalette(theme: ThemeMode): ChartThemePalette {
  if (theme === "light") {
    return {
      tooltipBg: "#ffffff",
      tooltipBorder: "#cbd5e1",
      tooltipText: "#0f172a",
      tooltipMuted: "#64748b",
      legendText: "#334155",
      axisLine: "#cbd5e1",
      axisLabel: "#475569",
      splitLine: "#e2e8f0",
      zoomBorder: "#cbd5e1",
      zoomBg: "#f8fafc",
      zoomFiller: "rgba(2, 132, 199, 0.14)",
      zoomAccent: "#0284c7",
      askPointFill: "rgba(220, 38, 38, 0.82)",
      askPointBorder: "#fecaca",
      bidPointFill: "rgba(5, 150, 105, 0.85)",
      bidPointBorder: "#a7f3d0",
      askLine: "#dc2626",
      bidLine: "#059669",
      accentCyan: "#0284c7",
      accentAmber: "#d97706",
      compareColors: ["#0284c7", "#dc2626", "#059669", "#d97706"],
      pieBorder: "#ffffff",
      piePalette: ["#dc2626", "#0284c7", "#059669", "#d97706", "#7c3aed", "#64748b"],
    };
  }

  return {
    tooltipBg: "#111824",
    tooltipBorder: "#2e435f",
    tooltipText: "#e6eef8",
    tooltipMuted: "#647892",
    legendText: "#93a6be",
    axisLine: "#26364d",
    axisLabel: "#93a6be",
    splitLine: "#1a2536",
    zoomBorder: "#26364d",
    zoomBg: "rgba(10, 15, 22, 0.55)",
    zoomFiller: "rgba(56, 189, 248, 0.15)",
    zoomAccent: "#38bdf8",
    askPointFill: "rgba(239, 68, 68, 0.85)",
    askPointBorder: "#fecaca",
    bidPointFill: "rgba(16, 185, 129, 0.9)",
    bidPointBorder: "#a7f3d0",
    askLine: "#f87171",
    bidLine: "#34d399",
    accentCyan: "#38bdf8",
    accentAmber: "#fbbf24",
    compareColors: ["#38bdf8", "#f87171", "#34d399", "#fbbf24"],
    pieBorder: "#111824",
    piePalette: ["#ef4444", "#38bdf8", "#10b981", "#f59e0b", "#a78bfa", "#64748b"],
  };
}
