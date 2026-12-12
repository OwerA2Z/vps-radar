export type ThemeMode = "dark" | "light";

export const THEME_STORAGE_KEY = "ns_radar_theme_v1";

export type ThemePreference = ThemeMode | "system";

export function readStoredTheme(): ThemePreference {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === "light" || raw === "dark") {
      return raw;
    }
  } catch {
    // 浏览器禁用存储时仍可使用当前页面的主题。
  }
  return "system";
}

// 偏好与当前配色分开，系统切换时不能把自动模式覆盖为固定主题。
const darkQuery = "(prefers-color-scheme: dark)";

export function resolveTheme(preference: ThemePreference): ThemeMode {
  if (preference !== "system") return preference;
  return typeof window !== "undefined" && window.matchMedia?.(darkQuery).matches ? "dark" : "light";
}

export function subscribeSystemTheme(update: () => void) {
  const media = window.matchMedia?.(darkQuery);
  media?.addEventListener("change", update);
  return () => media?.removeEventListener("change", update);
}

export function applyTheme(preference: ThemePreference): void {
  const theme = resolveTheme(preference);
  if (typeof document !== "undefined") {
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
  }
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, preference);
  } catch {
    // 浏览器禁用存储时仍可使用当前页面的主题。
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
      zoomFiller: "rgba(0, 120, 100, 0.14)",
      zoomAccent: "#007864",
      askPointFill: "rgba(220, 38, 38, 0.82)",
      askPointBorder: "#fecaca",
      bidPointFill: "rgba(5, 150, 105, 0.85)",
      bidPointBorder: "#a7f3d0",
      askLine: "#dc2626",
      bidLine: "#059669",
      accentCyan: "#007864",
      accentAmber: "#d97706",
      compareColors: ["#007864", "#dc2626", "#059669", "#d97706"],
      pieBorder: "#ffffff",
      piePalette: ["#dc2626", "#007864", "#059669", "#d97706", "#7c3aed", "#64748b"],
    };
  }

  return {
    tooltipBg: "#101e23",
    tooltipBorder: "#2e435f",
    tooltipText: "#e6eef8",
    tooltipMuted: "#647892",
    legendText: "#93a6be",
    axisLine: "#385058",
    axisLabel: "#93a6be",
    splitLine: "#23373d",
    zoomBorder: "#385058",
    zoomBg: "rgba(10, 15, 22, 0.55)",
    zoomFiller: "rgba(83, 225, 193, 0.15)",
    zoomAccent: "#53e1c1",
    askPointFill: "rgba(239, 68, 68, 0.85)",
    askPointBorder: "#fecaca",
    bidPointFill: "rgba(16, 185, 129, 0.9)",
    bidPointBorder: "#a7f3d0",
    askLine: "#f87171",
    bidLine: "#34d399",
    accentCyan: "#53e1c1",
    accentAmber: "#fbbf24",
    compareColors: ["#53e1c1", "#f87171", "#34d399", "#fbbf24"],
    pieBorder: "#101e23",
    piePalette: ["#ef4444", "#53e1c1", "#10b981", "#f59e0b", "#a78bfa", "#64748b"],
  };
}
