import type {
  AlertsReadCapability,
  ServicesStatusResponse,
  TabId,
  WatchlistCapability,
} from "../types";

export type FrontendTabId = Exclude<TabId, "admin">;

export const FRONTEND_TAB_ORDER: FrontendTabId[] = [
  "overview",
  "trends",
  "traders",
  "timeline",
  "watchlist",
  "calculator",
];

export const TAB_TO_MODULE_ID: Record<FrontendTabId, string> = {
  overview: "overview",
  trends: "trends",
  traders: "traders",
  timeline: "timeline",
  watchlist: "watchlist",
  calculator: "calculator",
};

export type TabAccessState = "ok" | "disabled" | "admin_only";

export function resolveTabAccessState(
  tab: TabId,
  servicesStatus: ServicesStatusResponse | null
): TabAccessState {
  if (tab === "admin") return "ok";
  const mod = servicesStatus?.modules?.[TAB_TO_MODULE_ID[tab]];
  if (!mod) return "ok";
  if (!mod.enabled) return "disabled";
  if (!mod.accessible) {
    return mod.effective_access === "disabled" ? "disabled" : "admin_only";
  }
  return "ok";
}

export function resolveTabVisibleInNav(
  tab: FrontendTabId,
  servicesStatus: ServicesStatusResponse | null
): boolean {
  const mod = servicesStatus?.modules?.[TAB_TO_MODULE_ID[tab]];
  if (!mod) return true;
  return mod.enabled;
}

export function resolveWatchlistCapability(
  publicMode: boolean,
  servicesStatus: ServicesStatusResponse | null
): WatchlistCapability {
  const cap = servicesStatus?.capabilities?.watchlist;
  if (cap) {
    return cap;
  }
  const serverDefault = !publicMode;
  return {
    readable: true,
    can_create: serverDefault,
    can_import: serverDefault,
    can_delete: serverDefault,
    use_server_storage: serverDefault,
  };
}

export function resolveAlertsReadCapability(
  publicMode: boolean,
  servicesStatus: ServicesStatusResponse | null
): AlertsReadCapability {
  const cap = servicesStatus?.capabilities?.alerts_read;
  if (cap) {
    return cap;
  }
  const serverDefault = !publicMode;
  return {
    use_server_storage: serverDefault,
    can_mark_read: serverDefault,
    can_mark_all_read: serverDefault,
  };
}

export function resolveDigestCardVisible(
  servicesStatus: ServicesStatusResponse | null
): boolean {
  if (servicesStatus?.capabilities && typeof servicesStatus.capabilities.digest_card_visible === "boolean") {
    return servicesStatus.capabilities.digest_card_visible;
  }
  const digestsMod = servicesStatus?.modules?.digests;
  return digestsMod ? digestsMod.enabled && digestsMod.accessible : true;
}

export type ActiveTabRenderMode =
  | "booting"
  | "blocked_disabled"
  | "blocked_admin_only"
  | "render_tab";

/**
 * 决定主内容区的渲染模式：
 * - 首屏以 /api/services/status 探针完成（servicesLoaded）作为壳层就绪依据，
 *   绝不因 GET /api/overview 返回普通 503 故障而阻塞 ?tab=trends / ?tab=traders / ?tab=admin 等其他可用页面。
 */
export function resolveActiveTabRenderMode(params: {
  activeTab: TabId;
  servicesLoaded: boolean;
  servicesStatus: ServicesStatusResponse | null;
}): ActiveTabRenderMode {
  const { activeTab, servicesLoaded, servicesStatus } = params;
  if (!servicesLoaded && activeTab !== "admin") {
    return "booting";
  }
  const accessState = resolveTabAccessState(activeTab, servicesStatus);
  if (activeTab !== "admin") {
    if (accessState === "disabled") return "blocked_disabled";
    if (accessState === "admin_only") return "blocked_admin_only";
  }
  return "render_tab";
}

export function isPolicyRejectionErrorCode(errorCode?: string): boolean {
  return (
    errorCode === "service_module_disabled" ||
    errorCode === "service_route_disabled"
  );
}

export function shouldAcceptServicesStatusSnapshot(
  incomingRevision: number,
  minRequiredRevision: number
): boolean {
  if (!Number.isFinite(incomingRevision) || !Number.isFinite(minRequiredRevision)) {
    return true;
  }
  return incomingRevision >= minRequiredRevision;
}

export type WatchlistStorageKind = "server" | "local";

export interface WatchlistWriteGuardResult {
  allowed: boolean;
  mismatch: boolean;
  reason: string | null;
}

/**
 * 关注页写操作来源一致性守卫：
 * 当预期存储源与当前已加载列表实际来源不一致（例如命中旧 Worker 返回 browser_local 或尚未刷新完成）时，
 * 禁止执行任何服务端增删或覆盖导入，彻底阻断“读本地却写全局”的误覆盖风险。
 */
export function evaluateWatchlistWriteGuard(params: {
  expectedStorage: WatchlistStorageKind;
  loadedStorage: WatchlistStorageKind | null;
  loading: boolean;
}): WatchlistWriteGuardResult {
  const { expectedStorage, loadedStorage, loading } = params;
  if (loading || loadedStorage === null) {
    return {
      allowed: false,
      mismatch: false,
      reason: "正在同步关注列表存储来源，请稍候...",
    };
  }
  if (loadedStorage !== expectedStorage) {
    return {
      allowed: false,
      mismatch: true,
      reason:
        expectedStorage === "server"
          ? "当前展示的并非服务端关注列表（可能命中旧进程缓存或策略刚切换），已锁定写入以防误覆盖全局数据，请先点击「重新拉取」。"
          : "当前列表存储来源与最新策略不一致，请先重新同步后再操作。",
    };
  }
  return {
    allowed: true,
    mismatch: false,
    reason: null,
  };
}
