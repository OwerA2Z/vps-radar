import { lazy, Suspense, useCallback, useEffect, useRef, useState, useLayoutEffect, useSyncExternalStore } from "react";
import {
  Activity,
  Ban,
  Calculator,
  ChevronDown,
  SlidersHorizontal,
  Database,
  Globe,
  Lock,
  Monitor,
  Moon,
  Radar,
  RefreshCw,
  Settings,
  ShieldAlert,
  Sparkles,
  Star,
  Sun,
  Trash2,
  TrendingUp,
  UserSearch,
} from "lucide-react";
import { ApiError, api, formatShortDate, generateOperationId, isAbortError } from "./api";
import { OverviewTab } from "./components/OverviewTab";
import { TabErrorBoundary } from "./components/TabErrorBoundary";
import { applyTheme, readStoredTheme, resolveTheme, subscribeSystemTheme, type ThemePreference } from "./theme";
import type {
  AdminOpState,
  CalculatorPrefill,
  DataMode,
  OverviewResponse,
  ServicesStatusResponse,
  TabId,
  TrendDays,
} from "./types";
import {
  FRONTEND_TAB_ORDER,
  type FrontendTabId,
  isPolicyRejectionErrorCode,
  resolveActiveTabRenderMode,
  resolveAlertsReadCapability,
  resolveDigestCardVisible,
  resolveTabAccessState,
  resolveTabVisibleInNav,
  resolveWatchlistCapability,
  shouldAcceptServicesStatusSnapshot,
} from "./utils/serviceAccess";

const TrendTab = lazy(() =>
  import("./components/TrendTab").then((m) => ({ default: m.TrendTab }))
);
const TradersTab = lazy(() =>
  import("./components/TradersTab").then((m) => ({ default: m.TradersTab }))
);
const UserTimelineTab = lazy(() =>
  import("./components/UserTimelineTab").then((m) => ({ default: m.UserTimelineTab }))
);
const WatchlistTab = lazy(() =>
  import("./components/WatchlistTab").then((m) => ({ default: m.WatchlistTab }))
);
const CalculatorTab = lazy(() =>
  import("./components/CalculatorTab").then((m) => ({ default: m.CalculatorTab }))
);
const AdminTab = lazy(() =>
  import("./components/AdminTab").then((m) => ({ default: m.AdminTab }))
);

const VALID_TABS = new Set<TabId>([
  "overview",
  "trends",
  "traders",
  "timeline",
  "watchlist",
  "calculator",
  "admin",
]);

const TAB_LABELS: Record<TabId, string> = {
  overview: "总览预警",
  trends: "价格趋势",
  traders: "倒手雷达榜",
  timeline: "查人时间线",
  watchlist: "我的关注",
  calculator: "残值计算器",
  admin: "管理后台",
};
const MANAGED_QUERY_KEYS = [
  "tab",
  "vendor",
  "sku",
  "days",
  "user",
  "calc_sku",
  "compare",
] as const;

interface UrlRouteState {
  tab: TabId;
  vendor: string;
  sku: string | null;
  days: TrendDays;
  compare: string[];
  user: string;
  calcSku: string | null;
}

function parseTrendDays(raw: string | null): TrendDays {
  const cleaned = (raw || "").trim();
  if (cleaned === "7") return 7;
  if (cleaned === "30") return 30;
  if (cleaned === "90") return 90;
  if (cleaned === "0") return 0;
  return 90;
}

function parseCompareSkus(raw: string | null): string[] {
  if (!raw) return [];
  const seen = new Set<string>();
  const list: string[] = [];
  for (const part of raw.split(",")) {
    const cleaned = part.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    list.push(cleaned);
    if (list.length >= 4) break;
  }
  return list.length >= 2 ? list : [];
}

function parseUrlState(search: string): UrlRouteState {
  const params = new URLSearchParams(search);
  const rawTab = (params.get("tab") || "").trim();
  const tab: TabId = VALID_TABS.has(rawTab as TabId) ? (rawTab as TabId) : "overview";
  const rawVendor = (params.get("vendor") || "").trim();
  const rawSku = (params.get("sku") || "").trim();
  const rawUser = (params.get("user") || "").trim();
  const rawCalcSku = (params.get("calc_sku") || "").trim();
  return {
    tab,
    vendor: tab === "trends" && rawVendor ? rawVendor : "ALL",
    sku: tab === "trends" && rawSku ? rawSku : null,
    days: tab === "trends" ? parseTrendDays(params.get("days")) : 90,
    compare: tab === "trends" ? parseCompareSkus(params.get("compare")) : [],
    user: tab === "timeline" && rawUser ? rawUser : "",
    calcSku: tab === "calculator" && rawCalcSku ? rawCalcSku : null,
  };
}

function buildUrlForState(state: UrlRouteState): string {
  // 仅修改本应用管理的 query 键，保留外部链接附带的其他无关参数与 hash
  const params = new URLSearchParams(window.location.search);
  for (const key of MANAGED_QUERY_KEYS) {
    params.delete(key);
  }
  if (state.tab !== "overview") {
    params.set("tab", state.tab);
  }
  if (state.tab === "trends") {
    if (state.vendor && state.vendor !== "ALL") {
      params.set("vendor", state.vendor);
    }
    if (state.sku) {
      params.set("sku", state.sku);
    }
    if (state.days !== 90) {
      params.set("days", String(state.days));
    }
    if (state.compare.length >= 2) {
      params.set("compare", state.compare.slice(0, 4).join(","));
    }
  }
  if (state.tab === "timeline" && state.user) {
    params.set("user", state.user);
  }
  if (state.tab === "calculator" && state.calcSku) {
    params.set("calc_sku", state.calcSku);
  }
  const qs = params.toString();
  const pathname = window.location.pathname || "/";
  const hash = window.location.hash || "";
  return qs ? `${pathname}?${qs}${hash}` : `${pathname}${hash}`;
}

function syncBrowserUrl(state: UrlRouteState, historyMode: "push" | "replace"): void {
  try {
    const nextUrl = buildUrlForState(state);
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextUrl === currentUrl) return;
    if (historyMode === "push") {
      window.history.pushState(null, "", nextUrl);
    } else {
      window.history.replaceState(null, "", nextUrl);
    }
  } catch {
    // 忽略受限环境下的 History API 异常
  }
}

export default function App() {
  const initialRouteRef = useRef<UrlRouteState | null>(null);
  if (initialRouteRef.current === null) {
    initialRouteRef.current = parseUrlState(window.location.search);
  }

  const [toolsOpen, setToolsOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const tabStrip = useRef<HTMLDivElement>(null);
  const [mode, setMode] = useState<DataMode>("all");
  const [preference, setPreference] = useState<ThemePreference>(readStoredTheme);
  // DOM 与图表使用同一份实际配色，固定主题不随系统变化。
  const theme = useSyncExternalStore(subscribeSystemTheme, () => resolveTheme(preference), () => resolveTheme(preference));
  const [activeTab, setActiveTab] = useState<TabId>(initialRouteRef.current.tab);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [overviewLoading, setOverviewLoading] = useState(false);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [servicesStatus, setServicesStatus] = useState<ServicesStatusResponse | null>(null);
  const [servicesLoaded, setServicesLoaded] = useState(false);
  const [servicesRefreshTick, setServicesRefreshTick] = useState(0);
  const [servicesSyncWarning, setServicesSyncWarning] = useState<string | null>(null);
  const minServiceRevisionRef = useRef(0);
  const pendingDataRefreshAfterPolicyRef = useRef(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [prefsVersion, setPrefsVersion] = useState(0);

  useLayoutEffect(() => {
    applyTheme(preference);
  }, [preference, theme]);

  const [trendVendor, setTrendVendor] = useState<string>(initialRouteRef.current.vendor);
  const [trendSku, setTrendSku] = useState<string | null>(initialRouteRef.current.sku);
  const [trendDays, setTrendDays] = useState<TrendDays>(initialRouteRef.current.days);
  const [trendCompareSkus, setTrendCompareSkus] = useState<string[]>(initialRouteRef.current.compare);
  const [selectedUser, setSelectedUser] = useState<string>(initialRouteRef.current.user);
  const [calcPrefill, setCalcPrefill] = useState<CalculatorPrefill | null>(
    initialRouteRef.current.calcSku ? { sku_key: initialRouteRef.current.calcSku } : null
  );

  const [syncing, setSyncing] = useState(false);
  const [syncPending, setSyncPending] = useState(false);
  const [syncPendingOpId, setSyncPendingOpId] = useState<string | null>(null);
  const [syncTrackUnmatched, setSyncTrackUnmatched] = useState(false);
  const [syncPendingNotice, setSyncPendingNotice] = useState<string | null>(null);
  const [syncChecking, setSyncChecking] = useState(false);
  const [demoBusy, setDemoBusy] = useState(false);
  const [toast, setToast] = useState<{ text: string; isError?: boolean } | null>(null);

  const syncPendingOpIdRef = useRef<string | null>(syncPendingOpId);
  syncPendingOpIdRef.current = syncPendingOpId;

  const overviewLoadedRef = useRef(false);
  overviewLoadedRef.current = overview !== null;

  const activeTabRef = useRef(activeTab);
  activeTabRef.current = activeTab;

  const trendVendorRef = useRef(trendVendor);
  trendVendorRef.current = trendVendor;

  const trendSkuRef = useRef(trendSku);
  trendSkuRef.current = trendSku;

  const trendDaysRef = useRef(trendDays);
  trendDaysRef.current = trendDays;

  const trendCompareRef = useRef(trendCompareSkus);
  trendCompareRef.current = trendCompareSkus;

  const selectedUserRef = useRef(selectedUser);
  selectedUserRef.current = selectedUser;

  const calcSkuRef = useRef<string | null>(calcPrefill?.sku_key ?? null);
  calcSkuRef.current = calcPrefill?.sku_key ?? null;

  const isTabVisibleInNav = useCallback(
    (tab: FrontendTabId): boolean => resolveTabVisibleInNav(tab, servicesStatus),
    [servicesStatus]
  );

  const overviewAccessState = resolveTabAccessState("overview", servicesStatus);
  const firstAvailableTab: FrontendTabId | null =
    FRONTEND_TAB_ORDER.find((t) => resolveTabAccessState(t, servicesStatus) === "ok") ?? null;

  const activeRenderMode = resolveActiveTabRenderMode({
    activeTab,
    servicesLoaded,
    servicesStatus,
  });

  // 壳层以受保护核心探针 GET /api/services/status 就绪为准，绝不因总览接口临时 503 卡死其他可用 Tab
  const isBootReady = servicesLoaded || overview !== null || activeTab === "admin";
  const publicMode = Boolean(servicesStatus?.public_mode ?? overview?.public_mode);
  const effectiveMode: DataMode = publicMode ? "real" : mode;
  const watchlistCap = resolveWatchlistCapability(publicMode, servicesStatus);
  const alertsReadCap = resolveAlertsReadCapability(publicMode, servicesStatus);
  const digestCardVisible = resolveDigestCardVisible(servicesStatus);

  const notify = useCallback((text: string, isError = false) => {
    setToast({ text, isError });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 5000);
    return () => window.clearTimeout(t);
  }, [toast]);

  // 首次加载时规范化非法或默认总览的查询参数，并监听浏览器前进/后退原子恢复状态
  useEffect(() => {
    const initial = initialRouteRef.current!;
    syncBrowserUrl(initial, "replace");

    const onPopState = () => {
      const parsed = parseUrlState(window.location.search);
      setActiveTab(parsed.tab);
      setTrendVendor(parsed.vendor);
      setTrendSku(parsed.sku);
      setTrendDays(parsed.days);
      setTrendCompareSkus(parsed.compare);
      setSelectedUser(parsed.user);
      setCalcPrefill(parsed.calcSku ? { sku_key: parsed.calcSku } : null);
    };

    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  // 加载前台服务可用状态（受防锁死保护；支持 min_revision 强制跨 Worker 直读与短重试防旧快照回退）
  useEffect(() => {
    const controller = new AbortController();
    let retryTimer: number | null = null;
    let attempts = 0;
    const MAX_STALE_RETRIES = 2;

    const fetchStatus = () => {
      const requiredRev = minServiceRevisionRef.current;
      api
        .getServicesStatus({
          minRevision: requiredRev > 0 ? requiredRev : undefined,
          signal: controller.signal,
        })
        .then((status) => {
          if (controller.signal.aborted) return;
          if (!shouldAcceptServicesStatusSnapshot(status.revision, minServiceRevisionRef.current)) {
            if (attempts < MAX_STALE_RETRIES) {
              attempts += 1;
              retryTimer = window.setTimeout(fetchStatus, 250);
              return;
            }
            setServicesSyncWarning(
              "服务端最新访问策略尚未完全同步到当前节点，请点击右侧按钮重新拉取。"
            );
            setServicesLoaded(true);
            return;
          }
          if (status.revision > minServiceRevisionRef.current) {
            minServiceRevisionRef.current = status.revision;
          }
          setServicesSyncWarning(null);
          setServicesStatus(status);
          setServicesLoaded(true);
          if (pendingDataRefreshAfterPolicyRef.current) {
            pendingDataRefreshAfterPolicyRef.current = false;
            setRefreshKey((k) => k + 1);
          }
        })
        .catch((err) => {
          if (isAbortError(err)) return;
          if (
            err instanceof ApiError &&
            err.errorCode === "service_policy_revision_pending" &&
            attempts < MAX_STALE_RETRIES
          ) {
            attempts += 1;
            retryTimer = window.setTimeout(fetchStatus, 250);
            return;
          }
          if (minServiceRevisionRef.current > 0) {
            setServicesSyncWarning(
              err instanceof Error
                ? `服务策略同步未完成（${err.message}），请点击重新拉取。`
                : "服务策略同步未完成，请点击重新拉取。"
            );
          }
          setServicesLoaded(true);
        });
    };

    fetchStatus();
    return () => {
      controller.abort();
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
      }
    };
  }, [servicesRefreshTick, refreshKey]);

  // 独立加载总览数据：仅驱动总览页与顶栏统计，不阻塞 ?tab=trends / ?tab=traders / ?tab=admin 等其他页面
  useEffect(() => {
    if (!servicesLoaded) return;
    if (overviewAccessState !== "ok") {
      setOverviewLoading(false);
      setOverviewError(null);
      return;
    }
    const controller = new AbortController();
    setOverviewLoading(true);
    if (!overviewLoadedRef.current) {
      setOverviewError(null);
    }

    api
      .getOverview(effectiveMode, controller.signal)
      .then((data) => {
        setOverview(data);
        setOverviewError(null);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        if (
          err instanceof ApiError &&
          (isPolicyRejectionErrorCode(err.errorCode) || err.status === 401)
        ) {
          // 明确命中策略停用或鉴权变更时刷新服务状态，转由受限状态卡片接管
          setServicesRefreshTick((k) => k + 1);
          setOverviewError(null);
          return;
        }
        const msg = err instanceof Error ? err.message : "加载总览失败";
        if (!overviewLoadedRef.current) {
          setOverviewError(msg);
        } else if (activeTabRef.current === "overview") {
          notify(msg, true);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setOverviewLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [effectiveMode, refreshKey, servicesLoaded, overviewAccessState, notify]);

  const refreshServicesStatus = useCallback(() => {
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const bumpAll = useCallback(() => {
    setRefreshKey((k) => k + 1);
  }, []);

  const handleServicePolicyChanged = useCallback((nextRevision?: number) => {
    if (
      typeof nextRevision === "number" &&
      Number.isFinite(nextRevision) &&
      nextRevision > minServiceRevisionRef.current
    ) {
      minServiceRevisionRef.current = nextRevision;
    }
    pendingDataRefreshAfterPolicyRef.current = true;
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const handleAuthChanged = useCallback(() => {
    pendingDataRefreshAfterPolicyRef.current = true;
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const handlePrefsChanged = useCallback(() => {
    setPrefsVersion((v) => v + 1);
    setRefreshKey((k) => k + 1);
  }, []);

  const applyServerSyncState = useCallback((op: AdminOpState) => {
    // 若本地正按特定 op_id 追踪某次超时提交，不以通用轮询状态盲目覆盖或解锁
    if (syncPendingOpIdRef.current) return;
    if (op.running) {
      setSyncPending(true);
      setSyncTrackUnmatched(false);
      setSyncPendingNotice(
        "服务端已有 RSS 同步任务正在后台执行中，结果待确认。请勿重复提交，点击「刷新状态」查看最新进度。"
      );
    } else {
      setSyncPending(false);
      setSyncTrackUnmatched(false);
      setSyncPendingNotice(null);
    }
  }, []);

  const handleClearSyncPending = useCallback(() => {
    setSyncPending(false);
    setSyncPendingOpId(null);
    setSyncTrackUnmatched(false);
    setSyncPendingNotice(null);
    bumpAll();
  }, [bumpAll]);

  const handleSyncRss = useCallback(
    async (onError?: (err: unknown, fallback: string) => void) => {
      if (syncing || syncPending) return;
      const opId = generateOperationId("sync");
      setSyncing(true);
      try {
        const res = await api.syncRss({ opId });
        setSyncPending(false);
        setSyncPendingOpId(null);
        setSyncTrackUnmatched(false);
        setSyncPendingNotice(null);
        if (res.lease_lost) {
          notify("RSS 同步任务租约已失效，已跳过陈旧写回，请稍后重试。", true);
        } else if (res.status === "ok") {
          notify(`RSS 同步完成：拉取 ${res.fetched} 帖，新增 ${res.added} 帖，解析交易 ${res.parsed_trades} 条。`);
        } else {
          notify(`RSS 同步失败：${res.error || "请检查服务端日志"}`, true);
        }
        bumpAll();
      } catch (err) {
        if (err instanceof ApiError && (err.isTimeout || err.status === 409)) {
          setSyncPending(true);
          setSyncTrackUnmatched(false);
          if (err.isTimeout) {
            setSyncPendingOpId(opId);
          } else {
            setSyncPendingOpId(null);
          }
          const notice =
            err.status === 409
              ? "服务端已有 RSS 同步任务正在后台执行中，请勿重复提交，点击「刷新状态」核对最新进度。"
              : "RSS 同步请求等待超时，后台任务可能仍在执行中，结果待确认。请勿重复提交，点击「刷新状态」核对本次提交的精确状态。";
          setSyncPendingNotice(notice);
          notify(
            err.status === 409
              ? "已有 RSS 同步任务在后台执行中，请勿重复提交"
              : "RSS 同步仍在后台执行，结果待确认，请勿重复提交"
          );
          return;
        }
        if (onError) {
          onError(err, "RSS 同步异常");
        } else if (err instanceof ApiError && err.status === 401) {
          notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
        } else {
          notify(err instanceof Error ? err.message : "RSS 同步异常", true);
        }
      } finally {
        setSyncing(false);
      }
    },
    [syncing, syncPending, notify, bumpAll]
  );

  const handleCheckSyncStatus = useCallback(
    async (onError?: (err: unknown, fallback: string) => void) => {
      if (syncChecking) return;
      setSyncChecking(true);
      try {
        const targetOpId = syncPendingOpIdRef.current;
        const ops = await api.getAdminOpsStatus({ syncOpId: targetOpId });
        const op = ops.sync;

        if (targetOpId) {
          const tracked = op.tracked;
          if (tracked && tracked.found) {
            if (tracked.running) {
              setSyncPending(true);
              setSyncTrackUnmatched(false);
              setSyncPendingNotice(
                "本次 RSS 同步任务仍在后台执行中，请勿重复提交，可稍后再次点击「刷新状态」。"
              );
              notify("本次 RSS 同步仍在后台执行中，请稍候再次刷新");
            } else {
              setSyncPending(false);
              setSyncPendingOpId(null);
              setSyncTrackUnmatched(false);
              setSyncPendingNotice(null);
              if (tracked.status === "ok") {
                notify(tracked.message || "本次 RSS 同步已完成");
              } else {
                notify(tracked.message || "本次 RSS 同步执行失败", true);
              }
              bumpAll();
            }
          } else {
            // 未查到该次 op_id 记录：绝不把其他后续轮次结果冒充为本次结果
            setSyncPending(true);
            setSyncTrackUnmatched(true);
            const unmatchedMsg =
              "未查到该次提交的终态记录，请核对最新同步时间后决定是否重新发起。";
            setSyncPendingNotice(unmatchedMsg);
            notify(unmatchedMsg, true);
            bumpAll();
          }
          return;
        }

        if (op.running) {
          setSyncPending(true);
          setSyncTrackUnmatched(false);
          setSyncPendingNotice(
            "RSS 同步任务仍在后台执行中，请勿重复提交，可稍后再次点击「刷新状态」。"
          );
          notify("RSS 同步仍在后台执行中，请稍候再次刷新");
        } else {
          setSyncPending(false);
          setSyncTrackUnmatched(false);
          setSyncPendingNotice(null);
          if (op.status === "ok") {
            notify(op.message || "RSS 同步已完成");
          } else if (op.status === "error") {
            notify(op.message || "最近一次 RSS 同步执行失败", true);
          } else {
            notify("当前无进行中的 RSS 同步任务");
          }
          bumpAll();
        }
      } catch (err) {
        if (onError) {
          onError(err, "查询同步任务状态失败");
        } else {
          notify(err instanceof Error ? err.message : "查询同步任务状态失败", true);
        }
      } finally {
        setSyncChecking(false);
      }
    },
    [syncChecking, notify, bumpAll]
  );

  const handleLoadDemo = async () => {
    setDemoBusy(true);
    try {
      const res = await api.loadDemo();
      notify(`已导入演示数据：${res.fetched} 帖 / ${res.parsed_trades} 条交易 / ${res.flip_pairs} 组低收高出记录。`);
      bumpAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
      } else {
        notify(err instanceof Error ? err.message : "导入演示数据失败", true);
      }
    } finally {
      setDemoBusy(false);
    }
  };

  const handleClearDemo = async () => {
    setDemoBusy(true);
    try {
      const res = await api.clearDemo();
      notify(`已清空演示数据（移除 ${res.deleted_posts} 帖），真实 RSS 数据未受影响。`);
      bumpAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
      } else {
        notify(err instanceof Error ? err.message : "清空演示数据失败", true);
      }
    } finally {
      setDemoBusy(false);
    }
  };

  const buildCurrentRoute = useCallback(
    (overrides: Partial<UrlRouteState>): UrlRouteState => ({
      tab: activeTabRef.current,
      vendor: trendVendorRef.current,
      sku: trendSkuRef.current,
      days: trendDaysRef.current,
      compare: trendCompareRef.current,
      user: selectedUserRef.current,
      calcSku: calcSkuRef.current,
      ...overrides,
    }),
    []
  );

  const handleSelectTab = useCallback(
    (tab: TabId) => {
      setActiveTab(tab);
      syncBrowserUrl(buildCurrentRoute({ tab }), "push");
    },
    [buildCurrentRoute]
  );

  const navigateToSku = useCallback(
    (vendor: string, skuKey?: string) => {
      const nextVendor = vendor || "ALL";
      const nextSku = skuKey ?? null;
      setTrendVendor(nextVendor);
      setTrendSku(nextSku);
      setTrendCompareSkus([]);
      trendCompareRef.current = [];
      setActiveTab("trends");
      syncBrowserUrl(
        buildCurrentRoute({ tab: "trends", vendor: nextVendor, sku: nextSku, compare: [] }),
        "push"
      );
    },
    [buildCurrentRoute]
  );

  const navigateToCompareSkus = useCallback(
    (skuKeys: string[]) => {
      const cleaned = skuKeys.filter(Boolean).slice(0, 4);
      if (cleaned.length < 2) {
        if (cleaned.length === 1) {
          navigateToSku("ALL", cleaned[0]);
        }
        return;
      }
      setTrendCompareSkus(cleaned);
      trendCompareRef.current = cleaned;
      setActiveTab("trends");
      syncBrowserUrl(buildCurrentRoute({ tab: "trends", compare: cleaned }), "push");
    },
    [buildCurrentRoute, navigateToSku]
  );

  const handleTrendRouteChange = useCallback(
    (
      next: { vendor: string; sku: string | null; days?: TrendDays; compare?: string[] },
      historyMode: "push" | "replace" = "push"
    ) => {
      const nextVendor = next.vendor || "ALL";
      const nextDays = next.days !== undefined ? next.days : trendDaysRef.current;
      const nextCompare = next.compare !== undefined ? next.compare : trendCompareRef.current;
      setTrendVendor(nextVendor);
      setTrendSku(next.sku);
      if (next.days !== undefined) {
        setTrendDays(next.days);
        trendDaysRef.current = next.days;
      }
      if (next.compare !== undefined) {
        setTrendCompareSkus(next.compare);
        trendCompareRef.current = next.compare;
      }
      if (activeTabRef.current === "trends") {
        syncBrowserUrl(
          buildCurrentRoute({
            tab: "trends",
            vendor: nextVendor,
            sku: next.sku,
            days: nextDays,
            compare: nextCompare,
          }),
          historyMode
        );
      }
    },
    [buildCurrentRoute]
  );

  const handleOpenCalculator = useCallback(
    (prefill: CalculatorPrefill) => {
      setCalcPrefill({ ...prefill });
      const nextSku = prefill.sku_key ?? null;
      calcSkuRef.current = nextSku;
      setActiveTab("calculator");
      syncBrowserUrl(buildCurrentRoute({ tab: "calculator", calcSku: nextSku }), "push");
    },
    [buildCurrentRoute]
  );

  const navigateToUser = useCallback(
    (creator: string) => {
      const cleaned = creator.trim();
      setSelectedUser(cleaned);
      setActiveTab("timeline");
      syncBrowserUrl(buildCurrentRoute({ tab: "timeline", user: cleaned }), "push");
    },
    [buildCurrentRoute]
  );

  const handleSelectUser = useCallback(
    (creator: string, historyMode: "push" | "replace" = "push") => {
      const cleaned = creator.trim();
      setSelectedUser(cleaned);
      if (activeTabRef.current === "timeline") {
        syncBrowserUrl(buildCurrentRoute({ tab: "timeline", user: cleaned }), historyMode);
      }
    },
    [buildCurrentRoute]
  );

  const syncMeta = overview?.sync_meta;
  const hasDemo = (overview?.stats.demo_posts ?? 0) > 0;
  const unreadCount = overview?.stats.unread_alerts ?? 0;
  const featuredNames = (overview?.featured_vendors ?? [])
    .map((v) => v.vendor || v.display_name)
    .filter(Boolean);
  // 从商家、预警或浏览器历史跳转时也要收起菜单，避免新页面被遮挡。
  useLayoutEffect(() => {
    setNavOpen(false);
    setToolsOpen(false);
    if (window.matchMedia?.("(max-width: 640px)").matches) window.scrollTo(0, 0);
  }, [activeTab]);

  // 只移动标签栏自身，不能让页面随选中标签跳动。
  useLayoutEffect(() => {
    const strip = tabStrip.current;
    const selected = strip?.querySelector<HTMLElement>(".active");
    if (!navOpen && strip && selected && strip.scrollWidth > strip.clientWidth) {
      strip.scrollLeft = selected.offsetLeft - (strip.clientWidth - selected.offsetWidth) / 2;
    }
  }, [activeTab, navOpen, servicesLoaded]);

  const brandSubtitle =
    featuredNames.length > 0
      ? `${featuredNames.join(" · ")} 重点行情与交易特征观测（仅采集官方公开 RSS）`
      : "NodeSeek VPS 实时行情与交易特征观测（仅采集官方公开 RSS）";

  return (
    <div className="app-shell">
      {/* 顶部全局栏 */}
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <div className="brand-icon">
              <Radar size={20} />
            </div>
            <div>
              <div className="brand-title">
                <span className="mobile-brand">VPS 行情雷达</span>
                <span className="desktop-title">{TAB_LABELS[activeTab]}</span>
                {overview && (
                  <span className={`status-pill ${overview.llm_enabled ? "llm-on" : ""}`}>
                    <Sparkles size={11} />
                    {overview.llm_enabled ? `AI 增强 (${overview.llm_model})` : "规则解析模式"}
                  </span>
                )}
                {isBootReady && publicMode && (
                  <span className="status-pill">
                    <Globe size={11} />
                    公开开放模式
                  </span>
                )}
              </div>
              <div className="brand-sub">{brandSubtitle}</div>
            </div>
          </div>

          <button
            type="button"
            className="btn mobile-tools"
            aria-controls="page-tools"
            aria-expanded={toolsOpen}
            onClick={() => setToolsOpen(!toolsOpen)}
          >
            <SlidersHorizontal size={16} />
            {syncPending ? "同步待确认" : syncing ? "同步中" : publicMode ? "工具" :
              mode === "real" ? "仅真实" : mode === "demo" ? "仅演示" : "全部数据"}
          </button>
          <div id="page-tools" className={`topbar-controls${toolsOpen ? " is-open" : ""}`}>
            <div className="segmented theme-picker" role="group" aria-label="外观主题">
              {([
                ["light", "浅色", Sun],
                ["dark", "深色", Moon],
                ["system", "跟随系统", Monitor],
              ] as const).map(([value, label, Icon]) => (
                <button
                  key={value}
                  type="button"
                  title={label}
                  aria-label={label}
                  aria-pressed={preference === value}
                  onClick={() => setPreference(value)}
                >
                  <Icon size={16} />
                </button>
              ))}
            </div>

            {!isBootReady ? (
              <span className="status-pill mono">
                <span className="status-dot" />
                正在连接雷达服务...
              </span>
            ) : (
              <>
                {/* 公开模式下隐藏演示开关与数据隔离切换 */}
                {!publicMode && (
                  <div className="segmented" title="切换真实数据与演示数据隔离视图">
                    <button className={mode === "all" ? "active" : ""} onClick={() => setMode("all")}>
                      全部
                    </button>
                    <button className={mode === "real" ? "active" : ""} onClick={() => setMode("real")}>
                      仅真实
                    </button>
                    <button className={mode === "demo" ? "active" : ""} onClick={() => setMode("demo")}>
                      仅演示
                    </button>
                  </div>
                )}

                {/* RSS 状态 */}
                <span className="status-pill mono" title={syncMeta?.error_message || "NodeSeek 官方公开 RSS 状态"}>
                  <span
                    className={`status-dot ${
                      syncMeta?.status === "ok" ? "ok" : syncMeta?.status === "error" ? "error" : ""
                    }`}
                  />
                  RSS:{" "}
                  {syncMeta?.last_sync_at ? formatShortDate(syncMeta.last_sync_at) : "等待同步"}
                </span>

                {publicMode ? (
                  <button className="btn" onClick={bumpAll} title="刷新当前页面数据">
                    <RefreshCw size={13} />
                    刷新视图
                  </button>
                ) : (
                  <>
                    <button
                      className="btn btn-primary"
                      onClick={() => void handleSyncRss()}
                      disabled={syncing || syncPending}
                      title={syncPendingNotice || undefined}
                    >
                      <RefreshCw size={13} className={syncing ? "spin" : ""} />
                      {syncing ? "同步中..." : syncPending ? "同步待确认" : "立即同步 RSS"}
                    </button>

                    {syncPending && (
                      <button
                        className="btn"
                        onClick={() => void handleCheckSyncStatus()}
                        disabled={syncChecking}
                        title="查询服务端同步任务最新状态"
                      >
                        <RefreshCw size={13} className={syncChecking ? "spin" : ""} />
                        {syncChecking ? "查询中..." : "刷新状态"}
                      </button>
                    )}

                    {syncPending && syncTrackUnmatched && (
                      <button
                        className="btn btn-ghost"
                        onClick={handleClearSyncPending}
                        title="核对最新同步时间后手动解除待确认状态"
                      >
                        清除待确认状态
                      </button>
                    )}

                    {!hasDemo ? (
                      <button className="btn" onClick={handleLoadDemo} disabled={demoBusy}>
                        <Database size={13} />
                        导入演示数据
                      </button>
                    ) : (
                      <button className="btn btn-danger" onClick={handleClearDemo} disabled={demoBusy}>
                        <Trash2 size={13} />
                        清空演示数据
                      </button>
                    )}
                  </>
                )}
              </>
            )}
          </div>
        </div>
      </header>

      {/* 主视图 Tab 导航（按服务模块开关动态显示，管理后台始终可见） */}
      <nav className="tabbar-wrap" aria-label="主导航">
        <div className="rail-logo"><Radar size={30} /> VPS 行情雷达</div>
        <div
          ref={tabStrip}
          id="page-tabs"
          className={`tabbar${navOpen ? " is-open" : ""}`}
          onClick={() => setNavOpen(false)}
        >
          {isTabVisibleInNav("overview") && (
            <button
              className={`tab-btn ${activeTab === "overview" ? "active" : ""}`}
              onClick={() => handleSelectTab("overview")}
            >
              <Activity size={14} />
              总览预警
              {overview && unreadCount > 0 && alertsReadCap.use_server_storage && (
                <span className="tab-badge">{unreadCount}</span>
              )}
            </button>
          )}

          {isTabVisibleInNav("trends") && (
            <button
              className={`tab-btn ${activeTab === "trends" ? "active" : ""}`}
              onClick={() => handleSelectTab("trends")}
            >
              <TrendingUp size={14} />
              价格趋势
            </button>
          )}

          {isTabVisibleInNav("traders") && (
            <button
              className={`tab-btn ${activeTab === "traders" ? "active" : ""}`}
              onClick={() => handleSelectTab("traders")}
            >
              <ShieldAlert size={14} />
              倒手雷达榜
            </button>
          )}

          {isTabVisibleInNav("timeline") && (
            <button
              className={`tab-btn ${activeTab === "timeline" ? "active" : ""}`}
              onClick={() => handleSelectTab("timeline")}
            >
              <UserSearch size={14} />
              查人时间线
            </button>
          )}

          {isTabVisibleInNav("watchlist") && (
            <button
              className={`tab-btn ${activeTab === "watchlist" ? "active" : ""}`}
              onClick={() => handleSelectTab("watchlist")}
            >
              <Star size={14} />
              我的关注
            </button>
          )}

          {isTabVisibleInNav("calculator") && (
            <button
              className={`tab-btn ${activeTab === "calculator" ? "active" : ""}`}
              onClick={() => handleSelectTab("calculator")}
            >
              <Calculator size={14} />
              残值计算器
            </button>
          )}

          <button
            className={`tab-btn ${activeTab === "admin" ? "active" : ""}`}
            onClick={() => handleSelectTab("admin")}
          >
            <Settings size={14} />
            管理后台
          </button>
        </div>
        <button
          className="mobile-nav-toggle"
          type="button"
          aria-label={navOpen ? "收起导航" : "展开全部导航"}
          aria-expanded={navOpen}
          aria-controls="page-tabs"
          onClick={() => setNavOpen(!navOpen)}
        >
          <ChevronDown size={18} />
        </button>
      </nav>

      {/* 内容区 */}
      <main className="main-content">
        {toast && (
          <div className={`toast-banner ${toast.isError ? "error" : ""}`}>
            <span>{toast.text}</span>
            <button className="btn btn-ghost btn-sm" onClick={() => setToast(null)}>
              关闭
            </button>
          </div>
        )}

        {servicesSyncWarning && (
          <div className="toast-banner error" role="alert">
            <span>{servicesSyncWarning}</span>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={refreshServicesStatus}
            >
              <RefreshCw size={12} />
              重新同步策略
            </button>
          </div>
        )}

        {activeRenderMode === "booting" ? (
          <div className="boot-state-wrap">
            <div className="panel boot-state-card">
              <div className="boot-state-icon">
                <Radar size={24} className="spin" />
              </div>
              <h2 className="boot-state-title">正在初始化 VPS 行情雷达</h2>
              <p className="boot-state-desc">正在同步服务状态与运行模式，请稍候...</p>
            </div>
          </div>
        ) : activeRenderMode === "blocked_disabled" || activeRenderMode === "blocked_admin_only" ? (
          <div className="boot-state-wrap">
            <div className="panel boot-state-card svc-blocked-card">
              <div
                className={`boot-state-icon ${
                  activeRenderMode === "blocked_disabled" ? "error" : "warn"
                }`}
              >
                {activeRenderMode === "blocked_disabled" ? <Ban size={24} /> : <Lock size={24} />}
              </div>
              <h2 className="boot-state-title">
                {activeRenderMode === "blocked_disabled"
                  ? `「${TAB_LABELS[activeTab]}」服务已被管理员临时停用`
                  : `「${TAB_LABELS[activeTab]}」当前仅限管理员访问`}
              </h2>
              <p className="boot-state-desc">
                {activeRenderMode === "blocked_disabled"
                  ? "该服务模块已被管理员临时停用，相关接口已暂停响应。您可以切换到其他可用页面，或前往管理后台恢复启用。"
                  : "该服务当前已被策略限制为仅管理员访问。请先前往管理后台登录管理员账号或配置访问令牌，或切换到其他可用页面。"}
                {firstAvailableTab === null
                  ? " 当前所有前台业务视图均不可用，您仍可前往管理后台调整服务开关与访问策略。"
                  : ""}
              </p>
              <div className="svc-blocked-actions">
                {firstAvailableTab !== null && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => handleSelectTab(firstAvailableTab)}
                  >
                    切换到可用页面（{TAB_LABELS[firstAvailableTab]}）
                  </button>
                )}
                <button
                  type="button"
                  className={firstAvailableTab === null ? "btn btn-primary" : "btn"}
                  onClick={() => handleSelectTab("admin")}
                >
                  <Settings size={14} />
                  前往管理后台
                </button>
                <button type="button" className="btn btn-ghost" onClick={refreshServicesStatus}>
                  <RefreshCw size={14} />
                  刷新状态
                </button>
              </div>
            </div>
          </div>
        ) : (
          <>
            {activeTab === "overview" && (
              <OverviewTab
                mode={effectiveMode}
                publicMode={publicMode}
                overview={overview}
                overviewLoading={overviewLoading}
                overviewError={overviewError}
                onRetryOverview={bumpAll}
                alertsReadCap={alertsReadCap}
                showDigest={digestCardVisible}
                refreshKey={refreshKey}
                prefsVersion={prefsVersion}
                onNavigateSku={navigateToSku}
                onNavigateUser={navigateToUser}
                onAlertsChanged={bumpAll}
                onNotify={notify}
              />
            )}

            {activeTab !== "overview" && (
              <TabErrorBoundary resetKey={activeTab}>
                <Suspense fallback={<div className="panel empty-state">正在加载视图模块...</div>}>
                  {activeTab === "trends" && (
                    <TrendTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      isAdmin={Boolean(servicesStatus?.is_admin)}
                      watchlistCap={watchlistCap}
                      theme={theme}
                      initialVendor={trendVendor}
                      initialSkuKey={trendSku}
                      initialDays={trendDays}
                      initialCompareSkus={trendCompareSkus}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onRouteChange={handleTrendRouteChange}
                      onNavigateUser={navigateToUser}
                      onOpenCalculator={handleOpenCalculator}
                      onWatchChanged={handlePrefsChanged}
                      onDataChanged={bumpAll}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "traders" && (
                    <TradersTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onWatchChanged={handlePrefsChanged}
                      onNavigateUser={navigateToUser}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "timeline" && (
                    <UserTimelineTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      theme={theme}
                      selectedUser={selectedUser}
                      refreshKey={refreshKey}
                      onSelectUser={handleSelectUser}
                      onNavigateSku={navigateToSku}
                      onWatchChanged={handlePrefsChanged}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "watchlist" && (
                    <WatchlistTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      serviceRevision={servicesStatus?.revision ?? 0}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onPrefsChanged={handlePrefsChanged}
                      onNavigateSku={navigateToSku}
                      onCompareSkus={navigateToCompareSkus}
                      onNavigateUser={navigateToUser}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "calculator" && (
                    <CalculatorTab
                      mode={effectiveMode}
                      prefill={calcPrefill}
                      refreshKey={refreshKey}
                      onNavigateSku={navigateToSku}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "admin" && (
                    <AdminTab
                      publicMode={publicMode}
                      overview={overview}
                      syncBusy={syncing}
                      syncPending={syncPending}
                      syncTrackUnmatched={syncTrackUnmatched}
                      syncPendingNotice={syncPendingNotice}
                      syncChecking={syncChecking}
                      onSyncRss={handleSyncRss}
                      onCheckSyncStatus={handleCheckSyncStatus}
                      onClearSyncPending={handleClearSyncPending}
                      onSyncOpStateObserved={applyServerSyncState}
                      onDataChanged={bumpAll}
                      onServicePolicyChanged={handleServicePolicyChanged}
                      onAuthChanged={handleAuthChanged}
                      onNotify={notify}
                    />
                  )}
                </Suspense>
              </TabErrorBoundary>
            )}
          </>
        )}
      </main>

      <footer className="site-footer">
        <div className="site-footer-inner">
          <span>
            数据源自 NodeSeek 官方公开 RSS，特征分与标签仅基于公开交易帖统计计算，仅供参考，不构成任何主观定性。
          </span>
          <span className="mono">
            {watchlistCap.use_server_storage && alertsReadCap.use_server_storage
              ? "服务端持久化存储关注与已读状态"
              : "免登录开放访问 · 关注与已读状态保存于本机浏览器"}
            {overview?.db_backend ? ` · DB: ${overview.db_backend}` : ""}
          </span>
        </div>
      </footer>
    </div>
  );
}
