import type { TraderItem } from "./types";

export const RISK_LABEL: Record<TraderItem["risk_level"], string> = {
  high: "高特征关注",
  medium: "中特征关注",
  low: "常规活跃",
};

export const RISK_SCORE_COLOR: Record<TraderItem["risk_level"], string> = {
  high: "#f87171",
  medium: "#fbbf24",
  low: "#34d399",
};

export function getTraderTagBadgeClass(tag: string): string {
  if (tag.includes("低收高出") || tag.includes("快转")) {
    return "badge-high";
  }
  if (tag.includes("交易占比") || tag.includes("高频") || tag.includes("高溢价")) {
    return "badge-medium";
  }
  return "badge-low";
}
