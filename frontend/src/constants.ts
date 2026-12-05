import type { AlertItem, TraderItem } from "./types";

export const RISK_LABEL: Record<TraderItem["risk_level"], string> = {
  high: "高特征关注",
  medium: "中特征关注",
  low: "常规活跃",
};

export const RISK_SCORE_COLOR: Record<TraderItem["risk_level"], string> = {
  high: "var(--status-danger-text)",
  medium: "var(--status-warn-text)",
  low: "var(--status-ok-text)",
};

export const SEVERITY_LABELS: Record<AlertItem["severity"] | "info", string> = {
  high: "高危",
  medium: "中危",
  low: "低优",
  info: "提示",
};

export const ALERT_TYPE_LABELS: Record<string, string> = {
  flip_loop: "低收高出闭环",
  high_freq_trader: "高频出货",
  price_spike: "高溢价偏离",
  bargain_drop: "低价漏油",
  custom_subscription: "自定义订阅",
  summary: "批量汇总",
  digest: "行情简报",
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
